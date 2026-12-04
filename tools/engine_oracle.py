#!/usr/bin/env python3
"""Intermediate-result oracle of the stage engine (columnar-stage-engine task 2.1).

    python3 -I tools/engine_oracle.py --engine-dir DIR --out FILE.json [--coverage FILE]
    python3 -I tools/engine_oracle.py --compare BASE.json NEW.json

Consumer: whoever rewrites `tablea2_parsefilter_repair.py` for speed. The five run-17 outputs cannot see an
in-between decision (which pair is related, which copy survives, which cell is dropped, in what order) that does
not move this year's outputs; the next export would then be cleaned differently. The oracle imports
DIR/tablea2_parsefilter_repair.py, wraps its stage-engine functions at run time (no edit of the script), runs the
engine and writes one sha256 per (input, jurisdiction, stream) of the intermediate results the engine produces.

Inputs (each is one key under "inputs" in the output):
  a:full                 `run_repair` on the full input with the shipped case file, the path `main` takes.
  b:<module>.<Class>.<test>  every test of every tests/ module that reads a tests/fixtures/*.json frame file,
                         run as the test is written, against the hooked engine (the module's engine globals are
                         pointed at the hooked module). Digests are keyed by test id.

Streams. An ORDERED stream hashes the items in the order the engine produced them (sha256 over a canonical
serialisation, fed in chunks). A SET stream hashes each item with sha256 and combines the item hashes by addition
mod 2**256 (finalised with the count), so a set or a dict keyed by identity needs no sort and no buffer: memory does
not grow with a jurisdiction's size. Nothing holds a jurisdiction's whole serialisation.

Failures a person running this after an engine change will meet are listed in the report
(archive/evidence-2026-12-04-columnar/oracle/report.md); the loud ones raise OracleSignatureError naming the hook.
"""
import argparse
import array
import collections.abc
import dataclasses
import dis
import gc
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True  # importing tests/ must not write into tests/

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
ENGINE_FILE = "tablea2_parsefilter_repair.py"
ORACLE_VERSION = 1

# The tests/fixtures files that are measurement targets or recorded oracle values, not record frames.
NOT_FRAME_FIXTURES = {"memory_targets.json", "old_export_oracle.json"}

# Every function the oracle wraps. The reason for each is in the report.
HOOKS = (
    "apply_stage_rules", "build_cells", "build_context", "build_row_identity", "match_count_from",
    "match_each_row_counts", "match_stage_counts", "relate", "resolve_rows", "_triangle_dropped_links",
    "resolve_cells", "apply_cell_decisions", "resolve_granularity", "_granularity_components",
)
# Hooks that produce no digest of their own (an entry point or the attribution anchor): counted only.
COUNT_ONLY = {"apply_stage_rules", "build_cells"}


class OracleSignatureError(RuntimeError):
    """A hooked function or the object it returns no longer has the shape the oracle reads."""


# ---------------------------------------------------------------------------------------------------------
# Canonical serialisation
# ---------------------------------------------------------------------------------------------------------

_FIELDS = {}


def _fields(cls):
    names = _FIELDS.get(cls)
    if names is None:
        names = _FIELDS[cls] = tuple(f.name for f in dataclasses.fields(cls))
    return names


def _e(x):
    """Canonical text of a value: type-tagged and length-prefixed, so two different values never share text.
    Numpy scalars read as the Python value; a set is sorted; a dict keeps its insertion order; a dataclass is its
    field names and values (no class name). An unknown type raises, so no object address is ever hashed."""
    t = type(x)
    if t is str:
        return "s%d:%s" % (len(x), x)
    if t is int:
        return "i%d;" % x
    if x is None:
        return "N"
    if t is bool:
        return "T" if x else "F"
    if t is tuple or t is list:
        return "(" + "".join([_e(v) for v in x]) + ")"
    if x is pd.NA:
        return "NA"
    if isinstance(x, (np.bool_,)):
        return "T" if x else "F"
    if isinstance(x, (np.integer,)):
        return "i%d;" % int(x)
    if isinstance(x, (float, np.floating)):
        return "f" + repr(float(x)) + ";"
    if isinstance(x, str):
        return "s%d:%s" % (len(x), str(x))
    if isinstance(x, tuple):
        return "(" + "".join([_e(v) for v in x]) + ")"
    if isinstance(x, (set, frozenset)):
        return "{" + "".join(sorted([_e(v) for v in x])) + "}"
    if isinstance(x, collections.abc.Mapping):
        return "<" + "".join([_e(k) + _e(v) for k, v in x.items()]) + ">"
    if dataclasses.is_dataclass(x) and not isinstance(x, type):
        return "D(" + ",".join([n + "=" + _e(getattr(x, n)) for n in _fields(type(x))]) + ")"
    raise TypeError("engine_oracle cannot serialise %s" % t.__name__)


def _keyset(ks):
    """A `_KeySet` (the project-number census value): its two forms with their prefixes."""
    return _e((sorted((k, tuple(sorted(v))) for k, v in ks.compact.items()),
               sorted((k, tuple(sorted(v))) for k, v in ks.numeric.items()),
               sorted(ks.drop_codes)))


def _juris_text(value):
    """The engine's `_norm_str`, kept here so attribution does not depend on the code under test."""
    if pd.isna(value):
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none"}:
        return ""
    return text.upper()


# ---------------------------------------------------------------------------------------------------------
# Streams and the sink
# ---------------------------------------------------------------------------------------------------------

_MASK = (1 << 256) - 1


class _OrderedStream:
    __slots__ = ("h", "n")

    def __init__(self):
        self.h = hashlib.sha256()
        self.n = 0

    def add(self, text):
        self.h.update(text.encode())
        self.n += 1

    def hexdigest(self):
        self.h.update(b"\x00count=%d" % self.n)
        return self.h.hexdigest()


class _SetStream:
    __slots__ = ("acc", "n")

    def __init__(self):
        self.acc = 0
        self.n = 0

    def add(self, text):
        self.acc = (self.acc + int.from_bytes(hashlib.sha256(text.encode()).digest(), "big")) & _MASK
        self.n += 1

    def hexdigest(self):
        return hashlib.sha256(b"set\x00%d\x00%d" % (self.n, self.acc)).hexdigest()


class Sink:
    """What the hooks write to: streams keyed (input, jurisdiction, stream), call counts keyed (input, name)."""

    def __init__(self):
        self.input = None
        self.cur = None  # jurisdiction of the most recent frame-receiving hook (the state attribution)
        self.streams = {}
        self.counts = {}
        self.attr = {}
        self.args = {}
        self.mismatch_examples = []
        self.depth_build_row_identity = 0
        self.depth_triangle = 0

    def begin_input(self, name):
        self.input = name
        self.cur = None
        self.streams.setdefault(name, {})
        self.counts.setdefault(name, collections.Counter())
        self.attr.setdefault(name, collections.Counter())
        self.args.setdefault(name, {})

    def count(self, name, n=1):
        self.counts[self.input][name] += n

    def stream(self, juris, name, kind):
        by_juris = self.streams[self.input].setdefault(juris, {})
        s = by_juris.get(name)
        if s is None:
            s = by_juris[name] = _OrderedStream() if kind == "ordered" else _SetStream()
        return s

    def touch(self, juris, name, kind):
        """Create the stream, so an empty result still has a digest and shows that the hook ran."""
        self.stream(juris, name, kind)

    def ordered(self, juris, name, text):
        self.stream(juris, name, "ordered").add(text)

    def unordered(self, juris, name, text):
        self.stream(juris, name, "set").add(text)

    def attribute(self, from_args, *, set_state=False, compare=True):
        """The jurisdiction of a hooked call. From the call's own arguments when they carry it (the primary
        method; every hooked function but `build_context` on a generator receives a frame, an evidence, a
        record or a cell list); from the state set by the last frame-receiving hook otherwise. When both exist
        they are compared, and a disagreement is counted."""
        s = self.attr[self.input]
        if from_args is None:
            if self.cur is None:
                s["unattributed"] += 1
                return ""
            s["by_state"] += 1
            return self.cur
        s["by_args"] += 1
        if compare and self.cur is not None and self.cur != from_args:
            s["mismatch"] += 1
            if len(self.mismatch_examples) < 20:
                self.mismatch_examples.append((self.input, self.cur, from_args))
        if set_state:
            self.cur = from_args
        return from_args

    def result(self):
        out = {}
        for name, by_juris in self.streams.items():
            out[name] = {
                "args": self.args[name],
                "attribution": dict(sorted(self.attr[name].items())),
                "counts": dict(sorted(self.counts[name].items())),
                "jurisdictions": {j: {k: s.hexdigest() for k, s in sorted(streams.items())}
                                  for j, streams in sorted(by_juris.items())},
            }
        return out


# ---------------------------------------------------------------------------------------------------------
# Tracking proxy for the containers the engine iterates with `.items()`
# ---------------------------------------------------------------------------------------------------------

class _Tracked(collections.abc.Mapping):
    """A read-only view of an evidence dict that records, per calling function, the order in which `.items()`
    yields its keys (the iteration order of every reader). No copy of the dict is made."""

    __slots__ = ("_d", "_name", "_j", "_sink")

    def __init__(self, d, name, juris, sink):
        self._d, self._name, self._j, self._sink = d, name, juris, sink

    def __getitem__(self, key):
        return self._d[key]

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)

    def __contains__(self, key):
        return key in self._d

    def get(self, key, default=None):
        return self._d.get(key, default)

    def keys(self):
        return self._d.keys()

    def values(self):
        return self._d.values()

    def __eq__(self, other):
        return self._d == (other._d if isinstance(other, _Tracked) else other)

    __hash__ = None

    def __repr__(self):
        return repr(self._d)

    def items(self):
        return self._reader(sys._getframe(1).f_code.co_name)

    def _reader(self, caller):
        sink, j = self._sink, self._j
        stream = "build_row_identity.items@%s@%s" % (self._name, caller)
        sink.count("reader:%s@%s" % (self._name, caller))
        st = sink.stream(j, stream, "ordered")
        st.add("|call|")
        buf = []
        try:
            for key, value in self._d.items():
                buf.append(_e(key))
                if len(buf) >= 4096:
                    st.add("".join(buf))
                    buf.clear()
                yield key, value
        finally:
            if buf:
                st.add("".join(buf))


# ---------------------------------------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------------------------------------

def _arg(fn, args, kw, pos, name):
    if name in kw:
        return kw[name]
    if len(args) > pos:
        return args[pos]
    raise OracleSignatureError("%s: argument %r (position %d) not found; the hooked function's signature changed, "
                               "update tools/engine_oracle.py" % (fn, name, pos))


def _juris_of_frame(frame):
    try:
        column = frame["JURIS_NAME"]
        return _juris_text(column.iloc[0]) if len(column) else None
    except (KeyError, AttributeError, TypeError):
        return None


def _juris_of_record(record):
    try:
        return _juris_text(record.get("JURIS_NAME"))
    except AttributeError:
        return None


def _juris_of_evidence(evidence):
    try:
        positions = evidence.positions
        return _juris_of_record(evidence.record_of(positions[0])) if len(positions) else None
    except (AttributeError, TypeError, IndexError, KeyError):
        return None


def _juris_of_records(records):
    try:
        if isinstance(records, pd.DataFrame):
            return _juris_of_frame(records)
        if isinstance(records, (list, tuple)) and records:
            return _juris_of_record(records[0])
    except (AttributeError, TypeError):
        pass
    return None


class Hooks:
    """Installs the wrappers on one engine module and holds the sink they write to."""

    def __init__(self, mod, sink):
        self.mod, self.sink = mod, sink
        self.originals = {}

    # -- helpers ---------------------------------------------------------------------------------------

    def _record_raise(self, name, j, exc):
        self.sink.ordered(j, name + ".raise", _e((type(exc).__name__, str(exc))))

    def _wrap(self, name, juris_of, post, *, set_state=False, compare=True, before=None, after=None):
        """Wrap `mod.<name>`. `juris_of(args, kw)` reads the jurisdiction from the arguments (None when they do
        not carry one). `post(args, kw, result, j)` writes the digests and may return a replacement result."""
        sink = self.sink
        orig = getattr(self.mod, name)
        self.originals[name] = orig

        def wrapper(*args, **kw):
            if juris_of is None:
                j = ""
            else:
                try:
                    j = sink.attribute(juris_of(args, kw), set_state=set_state, compare=compare)
                except OracleSignatureError:
                    raise
                except Exception as exc:
                    raise OracleSignatureError("%s: attribution failed (%r); update tools/engine_oracle.py" % (name, exc))
            sink.count(name)
            if before:
                before(args, kw)
            try:
                result = orig(*args, **kw)
            except BaseException as exc:
                self._record_raise(name, j, exc)
                raise
            finally:
                if after:
                    after()
            if post is None:
                return result
            try:
                replaced = post(args, kw, result, j)
            except OracleSignatureError:
                raise
            except (AttributeError, TypeError, KeyError, IndexError) as exc:
                raise OracleSignatureError("%s: the result no longer has the shape the oracle reads (%r); "
                                           "update tools/engine_oracle.py" % (name, exc))
            return result if replaced is None else replaced

        wrapper.__wrapped__ = orig
        wrapper.__name__ = name
        setattr(self.mod, name, wrapper)

    # -- install ---------------------------------------------------------------------------------------

    def install(self):
        mod, sink = self.mod, self.sink
        missing = [name for name in HOOKS if not hasattr(mod, name)]
        if missing:
            raise OracleSignatureError("hooked functions missing from the engine: %s; update tools/engine_oracle.py"
                                       % ", ".join(missing))

        def frame_arg(name, pos, arg):
            return lambda a, k: _juris_of_frame(_arg(name, a, k, pos, arg))

        def evidence_arg(name, pos):
            return lambda a, k: _juris_of_evidence(_arg(name, a, k, pos, "evidence"))

        # apply_stage_rules: the entry point; its flags are recorded as the input's arguments.
        def asr_args(a, k):
            given = _arg("apply_stage_rules", a, k, 2, "disambiguation") if (len(a) > 2 or "disambiguation" in k) else None
            sink.args[sink.input] = {
                "require_all_corrections": bool(k.get("require_all_corrections", False)),
                "match_count_entries": bool(k.get("match_count_entries", True)),
                "disambiguation_given": given is not None,
            }
        self._wrap("apply_stage_rules", None, None, before=asr_args)

        # build_cells: the first call of a jurisdiction in the loop; anchors the state attribution.
        self._wrap("build_cells", frame_arg("build_cells", 0, "df"), None, set_state=True, compare=False)

        # build_context: receives records (often a generator), so it is attributed from the state when the
        # records cannot be read without consuming them.
        def post_context(a, k, ctx, j):
            ss = sink.unordered
            for field in ("project_numbers", "drop_codes", "unit_letter_streets", "filing_ids", "address_ids"):
                sink.touch(j, "build_context." + field, "set")
            for scope, keys in ctx.project_numbers.items():
                ss(j, "build_context.project_numbers", _e(scope) + _keyset(keys))
            for juris, codes in ctx.drop_codes.items():
                ss(j, "build_context.drop_codes", _e((juris, sorted(codes))))
            for street in ctx.unit_letter_streets:
                ss(j, "build_context.unit_letter_streets", _e(street))
            for filing, ids in ctx.filing_ids.items():
                ss(j, "build_context.filing_ids", _e((filing, sorted(ids))))
            for address, ids in ctx.address_ids.items():
                ss(j, "build_context.address_ids", _e((address, sorted(ids))))
        self._wrap("build_context", lambda a, k: _juris_of_records(_arg("build_context", a, k, 0, "records")),
                   post_context)

        # build_row_identity: relations in iteration order, unrelated pairs, case verdicts, stage relations,
        # identity groups; returns the evidence with order-tracking views of the three ordered dicts.
        def post_identity(a, k, ev, j):
            st = sink.stream(j, "build_row_identity.relations", "ordered")
            buf = []
            for pair, relation in ev.relations.items():
                buf.append(_e(pair) + _e(relation))
                if len(buf) >= 2048:
                    st.add("".join(buf))
                    buf.clear()
            st.add("".join(buf))
            sink.touch(j, "build_row_identity.unrelated", "set")
            for pair in ev.unrelated:
                sink.unordered(j, "build_row_identity.unrelated", _e(pair))
            for name in ("case_verdicts", "stage_relations"):
                sink.touch(j, "build_row_identity." + name, "ordered")
                for key, value in getattr(ev, name).items():
                    sink.ordered(j, "build_row_identity." + name, _e(key) + _e(value))
            sink.ordered(j, "build_row_identity.identity_groups", _e(ev.groups))
            return dataclasses.replace(
                ev,
                relations=_Tracked(ev.relations, "relations", j, sink),
                case_verdicts=_Tracked(ev.case_verdicts, "case_verdicts", j, sink),
                stage_relations=_Tracked(ev.stage_relations, "stage_relations", j, sink))

        def bri_before(a, k):
            sink.depth_build_row_identity += 1

        def bri_after():
            sink.depth_build_row_identity -= 1
        self._wrap("build_row_identity", frame_arg("build_row_identity", 0, "frame"), post_identity,
                   set_state=True, before=bri_before, after=bri_after)

        # the three case-file matchers: which records each hand decision binds to.
        for name in ("match_count_from", "match_each_row_counts", "match_stage_counts"):
            def post_match(a, k, result, j, name=name):
                sink.touch(j, name + ".result", "ordered")
                for entry in result:
                    sink.ordered(j, name + ".result", _e(entry))
            self._wrap(name, frame_arg(name, 0, "frame"), post_match, set_state=True)

        # resolve_rows: row dispositions and flags, notes dispositions, copy typos, separate pairs.
        def post_rows(a, k, result, j):
            for field, kind in (("row_dispositions", "set"), ("notes_dispositions", "set"), ("copy_typos", "ordered"),
                                ("separate", "set")):
                sink.touch(j, "resolve_rows." + field, kind)
            for src, changes in result.row_dispositions.items():
                sink.unordered(j, "resolve_rows.row_dispositions", _e((src, changes)))
            for key, verdict in result.notes_dispositions.items():
                sink.unordered(j, "resolve_rows.notes_dispositions", _e((key, verdict)))
            for typo in result.copy_typos:
                sink.ordered(j, "resolve_rows.copy_typos", _e(typo))
            for pair in result.separate:
                sink.unordered(j, "resolve_rows.separate", _e(pair))
        self._wrap("resolve_rows", frame_arg("resolve_rows", 0, "frame"), post_rows, set_state=True)

        # _triangle_dropped_links: the C6-15 / C6-22 dropped links.
        def post_dropped(a, k, dropped, j):
            sink.touch(j, "_triangle_dropped_links.dropped", "set")
            for pair in dropped:
                sink.unordered(j, "_triangle_dropped_links.dropped", _e(pair))

        def triangle_before(a, k):
            sink.depth_triangle += 1

        def triangle_after():
            sink.depth_triangle -= 1
        self._wrap("_triangle_dropped_links",
                   lambda a, k: _juris_of_evidence(_arg("_triangle_dropped_links", a, k, 2, "evidence")
                                                   if (len(a) > 2 or "evidence" in k) else None),
                   post_dropped, before=triangle_before, after=triangle_after)

        # resolve_cells and apply_cell_decisions: cell dispositions (apply_cell_decisions runs twice per
        # jurisdiction; its stream holds both calls, in order).
        def post_actions(a, k, actions, j):
            sink.touch(j, "resolve_cells.actions", "set")
            for key, disposition in actions.items():
                sink.unordered(j, "resolve_cells.actions", _e((key, disposition)))
        self._wrap("resolve_cells", evidence_arg("resolve_cells", 1), post_actions)

        def post_decided(a, k, dispositions, j):
            st = sink.stream(j, "apply_cell_decisions.result", "ordered")
            st.add("|call|")
            for key, disposition in sorted(dispositions.items(), key=lambda item: item[0]):
                st.add(_e((key, disposition)))
        self._wrap("apply_cell_decisions", evidence_arg("apply_cell_decisions", 2), post_decided)

        # resolve_granularity: R7's cell dispositions and its groups in order.
        def post_granularity(a, k, result, j):
            sink.touch(j, "resolve_granularity.cell_dispositions", "set")
            sink.touch(j, "resolve_granularity.groups", "ordered")
            for key, disposition in result.cell_dispositions.items():
                sink.unordered(j, "resolve_granularity.cell_dispositions", _e((key, disposition)))
            for group in result.groups:
                sink.ordered(j, "resolve_granularity.groups", _e(group))
        self._wrap("resolve_granularity", frame_arg("resolve_granularity", 0, "frame"), post_granularity,
                   set_state=True)

        # _granularity_components: R7's connected components of one event, members in order.
        def juris_components(a, k):
            cells = _arg("_granularity_components", a, k, 0, "cells")
            record_at = _arg("_granularity_components", a, k, 1, "record_at")
            return _juris_of_record(record_at(cells[0].src)) if len(cells) else None

        def post_components(a, k, components, j):
            if not hasattr(components, "__len__"):
                components = list(components)
            sink.touch(j, "_granularity_components.components", "ordered")
            for members in components:
                sink.ordered(j, "_granularity_components.components", _e(tuple(members)))
            return components
        self._wrap("_granularity_components", juris_components, post_components)

        self._install_relate()

    def _install_relate(self):
        """`relate` is called once per blocked pair (not digested: `build_row_identity.relations` and
        `.unrelated` hold those results); every other call is digested, in call order, with both records."""
        mod, sink = self.mod, self.sink
        orig = mod.relate
        self.originals["relate"] = orig

        def wrapper(*args, **kw):
            if sink.depth_build_row_identity:
                sink.counts[sink.input]["relate@blocking"] += 1
                return orig(*args, **kw)
            try:
                a = _arg("relate", args, kw, 0, "a")
                b = _arg("relate", args, kw, 1, "b")
                j = sink.attribute(_juris_of_record(a))
            except OracleSignatureError:
                raise
            except Exception as exc:
                raise OracleSignatureError("relate: attribution failed (%r); update tools/engine_oracle.py" % (exc,))
            sink.count("relate")
            if sink.depth_triangle:
                sink.count("relate@triangle")
            try:
                relation = orig(*args, **kw)
            except BaseException as exc:
                self._record_raise("relate", j, exc)
                raise
            try:
                case_verdict = kw.get("case_verdict")
                sink.ordered(j, "relate.calls", _e((sorted(dict(a).items()), sorted(dict(b).items()),
                                                    case_verdict)) + _e(relation))
            except (AttributeError, TypeError, ValueError) as exc:
                raise OracleSignatureError("relate: arguments or result no longer serialise (%r); "
                                           "update tools/engine_oracle.py" % (exc,))
            return relation

        wrapper.__wrapped__ = orig
        wrapper.__name__ = "relate"
        mod.relate = wrapper


# ---------------------------------------------------------------------------------------------------------
# Loading the engine
# ---------------------------------------------------------------------------------------------------------

def load_engine(engine_dir):
    path = Path(engine_dir).resolve() / ENGINE_FILE
    spec = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------------------
# Input (a): the full input through `run_repair`, the path `main` takes
# ---------------------------------------------------------------------------------------------------------

OUTPUTS = (("cleaned", "out/tablea2_cleaned_parsefilter_repair.csv"), ("verify_log", "verify_log.csv"),
           ("possible_typos", "out/possible_typos.csv"), ("cleaning_summary", "out/cleaning_summary.csv"),
           ("prefilter", "prefilter.csv"))


def run_full(sink, mod, input_csv, workdir):
    sink.begin_input("a:full")
    input_csv = Path(input_csv).resolve()
    # `main` reads `require_all_corrections` as `input == _REPO_ROOT/tablea2.csv`; the engine under test may sit
    # outside the tree that holds the input (the starting snapshot), so its root is the input's folder.
    mod._REPO_ROOT = input_csv.parent
    with tempfile.TemporaryDirectory(dir=workdir) as scratch:
        scratch = Path(scratch)
        default_input = input_csv == (input_csv.parent / "tablea2.csv")
        mod.run_repair(mod._REPO_ROOT, scratch / "out", None if default_input else input_csv,
                       verify_log=scratch / "verify_log.csv", dump_prefilter=scratch / "prefilter.csv")
        sink.args["a:full"]["outputs_sha256"] = {name: sha256_file(scratch / rel) for name, rel in OUTPUTS}


# ---------------------------------------------------------------------------------------------------------
# Input (b): the tests that read fixture frames, run against the hooked engine
# ---------------------------------------------------------------------------------------------------------

def fixture_test_modules(tests_dir):
    """The tests/*.py modules whose source names a frame fixture file of tests/fixtures/."""
    frame_fixtures = sorted(p.name for p in (tests_dir / "fixtures").glob("*.json") if p.name not in NOT_FRAME_FIXTURES)
    modules = []
    for path in sorted(tests_dir.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        if any(name in text or name[:-5] in text for name in frame_fixtures):
            modules.append(path)
    return frame_fixtures, modules


def _engine_globals(module):
    return [name for name, value in vars(module).items()
            if isinstance(value, types.ModuleType) and hasattr(value, "apply_stage_rules") and hasattr(value, "relate")]


class _Result(unittest.TestResult):
    def __init__(self, sink, outcomes):
        super().__init__()
        self.sink, self.outcomes = sink, outcomes

    def startTest(self, test):
        super().startTest(test)
        self.sink.begin_input("b:" + test.id())
        self.outcomes[test.id()] = "ok"

    def _mark(self, test, label):
        self.outcomes[test.id()] = label

    def addError(self, test, err):
        super().addError(test, err)
        self._mark(test, "error")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._mark(test, "failure")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._mark(test, "skipped")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._mark(test, "expected_failure")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._mark(test, "unexpected_success")


def run_fixture_tests(sink, mod, engine_dir, tests_dir):
    os.environ["F2A_DATA_CLEANUP"] = str(Path(engine_dir).resolve())
    os.environ["F2B_DATA_CLEANUP"] = str(Path(engine_dir).resolve())
    frame_fixtures, paths = fixture_test_modules(tests_dir)
    if not paths:
        raise OracleSignatureError("no tests/ module reads a frame fixture; update tools/engine_oracle.py")
    outcomes = {}
    modules = []
    for path in paths:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        names = _engine_globals(module)
        if not names:
            raise OracleSignatureError("%s: no global holds the engine module; update tools/engine_oracle.py" % path.name)
        for name in names:
            setattr(module, name, mod)
        modules.append(module)
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(m) for m in modules)
    sink.begin_input("b:setup")  # class-level fixtures run before the first test of a class
    result = _Result(sink, outcomes)
    suite.run(result)
    summary = collections.Counter(outcomes.values())
    return {"fixtures": frame_fixtures, "modules": [p.name for p in paths], "tests": len(outcomes),
            "outcomes": dict(sorted(summary.items())), "by_test": dict(sorted(outcomes.items()))}


# ---------------------------------------------------------------------------------------------------------
# Branch coverage of the engine functions, from stdlib sys.monitoring (Python 3.12+)
# ---------------------------------------------------------------------------------------------------------

def _code_objects(code):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _code_objects(const)


def engine_functions(mod, roots=("apply_stage_rules",)):
    """The stage engine: every module-level function reachable by name from `apply_stage_rules`, and every method
    of a module class that such code names. The CSV structural repair and `main` are not reachable from it."""
    file = mod.__file__

    def function_of(obj):
        obj = getattr(obj, "__wrapped__", obj)
        return obj if isinstance(obj, types.FunctionType) and obj.__code__.co_filename == file else None

    classes = {n: c for n, c in vars(mod).items() if isinstance(c, type) and c.__module__ == mod.__name__}
    seen, stack, used_classes = {}, list(roots), set()
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        func = function_of(getattr(mod, name))
        seen[name] = func
        for code in _code_objects(func.__code__):
            for ref in code.co_names:
                target = getattr(mod, ref, None)
                if target is not None and function_of(target) is not None:
                    stack.append(ref)
                if ref in classes:
                    used_classes.add(ref)
    functions = list(seen.values())
    for cname in sorted(used_classes):
        for member in vars(classes[cname]).values():
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            elif isinstance(member, property):
                member = member.fget
            func = function_of(member) if member is not None else None
            if func is not None:
                functions.append(func)
    return functions


class Coverage:
    """BRANCH events of every conditional jump and loop test in the engine functions' code objects. A location
    stops firing (`DISABLE`) once both of its destinations have been seen."""

    _JUMPS = {"POP_JUMP_IF_FALSE": ("false", "true"), "POP_JUMP_IF_TRUE": ("true", "false"),
              "POP_JUMP_IF_NONE": ("is None", "is not None"), "POP_JUMP_IF_NOT_NONE": ("is not None", "is None")}

    def __init__(self, functions):
        self.mon = sys.monitoring
        self.codes = {}
        for func in functions:
            for code in _code_objects(func.__code__):
                self.codes[code] = None
        self.static = {}   # (code, offset) -> list of (dest offset, description)
        self.lines = {}    # code -> {offset: line}
        for code in self.codes:
            self._analyse(code)
        self.seen = {}
        self.unexpected = 0
        self.tool = self.mon.COVERAGE_ID

    def _analyse(self, code):
        instructions = list(dis.get_instructions(code, adaptive=False))
        lines, line = {}, code.co_firstlineno
        for ins in instructions:
            if ins.positions is not None and ins.positions.lineno is not None:
                line = ins.positions.lineno
            lines[ins.offset] = line
        self.lines[code] = lines
        for index, ins in enumerate(instructions):
            if index + 1 >= len(instructions):
                continue
            fall = instructions[index + 1].offset
            if ins.opname in self._JUMPS:
                jump_label, fall_label = self._JUMPS[ins.opname]
                self.static[(code, ins.offset)] = [(ins.argval, "if %s" % jump_label), (fall, "if %s" % fall_label)]
            elif ins.opname == "FOR_ITER":
                # exhaustion jumps past the END_FOR and POP_TOP that follow the loop body
                self.static[(code, ins.offset)] = [(ins.argval + 4, "loop exhausted"), (fall, "next item")]

    def start(self):
        events = self.mon.events
        self.mon.use_tool_id(self.tool, "engine_oracle")
        disable = self.mon.DISABLE
        seen = self.seen

        def on_branch(code, offset, dest):
            key = (code, offset)
            dests = seen.get(key)
            if dests is None:
                dests = seen[key] = set()
            dests.add(dest)
            return disable if len(dests) >= 2 else None

        self.mon.register_callback(self.tool, events.BRANCH, on_branch)
        for code in self.codes:
            self.mon.set_local_events(self.tool, code, events.BRANCH)

    def stop(self):
        for code in self.codes:
            self.mon.set_local_events(self.tool, code, 0)
        self.mon.register_callback(self.tool, self.mon.events.BRANCH, None)
        self.mon.free_tool_id(self.tool)

    def report(self):
        modeled = {(code, off): {d for d, _ in dests} for (code, off), dests in self.static.items()}
        self.unexpected = sum(1 for key, got in self.seen.items() if not got <= modeled.get(key, set()))
        unreached, entered, never_entered = [], set(), set()
        for (code, off), dests in sorted(self.static.items(), key=lambda kv: (kv[0][0].co_firstlineno, kv[0][0].co_qualname, kv[0][1])):
            got = self.seen.get((code, off), set())
            for dest, label in dests:
                if dest not in got:
                    unreached.append((code.co_qualname, code.co_firstlineno, self.lines[code][off], label,
                                      self.lines[code].get(dest, 0), off, dest, not got))
        branch_locations = len(self.static)
        total_targets = 2 * branch_locations
        functions = sorted({(code.co_qualname, code.co_firstlineno) for code in self.codes})
        return unreached, branch_locations, total_targets, functions

    def write(self, path, input_names):
        unreached, locations, targets, functions = self.report()
        with open(path, "w", encoding="utf-8") as f:
            f.write("# Branch targets neither input reached (engine functions, sys.monitoring BRANCH).\n")
            f.write("# inputs: %s\n" % ", ".join(input_names))
            f.write("# code objects instrumented: %d (functions, nested functions, lambdas, generator expressions)\n"
                    % len(functions))
            f.write("# branch locations: %d; branch targets: %d; unreached targets: %d; monitor destinations not in "
                    "the static model: %d\n" % (locations, targets, len(unreached), self.unexpected))
            f.write("# columns: function<TAB>function first line<TAB>branch line<TAB>branch target<TAB>target line"
                    "<TAB>never entered (both targets unseen)\n")
            for qual, first, line, label, tline, off, dest, never in unreached:
                f.write("%s\t%d\t%d\t%s\t%d\t%s\n" % (qual, first, line, label, tline, "yes" if never else "no"))
        return len(unreached), locations, targets, len(functions)


# ---------------------------------------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------------------------------------

def compare(base_path, new_path, out=sys.stdout):
    base, new = (json.loads(Path(p).read_text()) for p in (base_path, new_path))
    diffs = 0
    print("base:", base_path, " new:", new_path, file=out)
    for key in sorted(set(base["meta"]["inputs_sha256"]) | set(new["meta"]["inputs_sha256"])):
        if base["meta"]["inputs_sha256"].get(key) != new["meta"]["inputs_sha256"].get(key):
            print("NOTE input file differs: %s (digests below are then not comparable)" % key, file=out)
    for name in sorted(set(base["inputs"]) | set(new["inputs"])):
        if name not in base["inputs"] or name not in new["inputs"]:
            print("DIFF input only in %s: %s" % ("new" if name in new["inputs"] else "base", name), file=out)
            diffs += 1
            continue
        b, n = base["inputs"][name], new["inputs"][name]
        for section in ("args", "counts"):
            if b[section] != n[section]:
                print("DIFF %s %s: base=%s new=%s" % (name, section, json.dumps(b[section], sort_keys=True),
                                                      json.dumps(n[section], sort_keys=True)), file=out)
                diffs += 1
        for juris in sorted(set(b["jurisdictions"]) | set(n["jurisdictions"])):
            bs, ns = b["jurisdictions"].get(juris), n["jurisdictions"].get(juris)
            if bs is None or ns is None:
                print("DIFF %s jurisdiction %r only in %s" % (name, juris, "new" if ns is not None else "base"), file=out)
                diffs += 1
                continue
            for stream in sorted(set(bs) | set(ns)):
                if bs.get(stream) != ns.get(stream):
                    state = "missing in new" if stream not in ns else "missing in base" if stream not in bs else "digest differs"
                    print("DIFF %s | jurisdiction %s | %s | %s" % (name, juris, stream, state), file=out)
                    diffs += 1
    checks = new.get("checks", {})
    if checks.get("unfired_on_a"):
        print("FAIL hooks that never fired on a:full: %s" % ", ".join(checks["unfired_on_a"]), file=out)
        diffs += 1
    print("ORACLE_EQUAL" if not diffs else "ORACLE_DIFF %d" % diffs, file=out)
    return 0 if not diffs else 1


# ---------------------------------------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--engine-dir", type=Path, help="folder holding tablea2_parsefilter_repair.py, "
                        "template_spec.json and reference/")
    parser.add_argument("--out", type=Path, help="digest file (JSON)")
    parser.add_argument("--coverage", type=Path, help="write the unreached branch targets to this file")
    parser.add_argument("--input", type=Path, default=REPO / "tablea2.csv", help="the full input (default: tablea2.csv)")
    parser.add_argument("--tests-dir", type=Path, default=REPO / "tests")
    parser.add_argument("--workdir", type=Path, default=None, help="where the full run's five outputs are written "
                        "while they are hashed (default: the system temp folder)")
    parser.add_argument("--only", choices=("a", "b"), help="development only: run one input; the file is then partial")
    parser.add_argument("--compare", nargs=2, metavar=("BASE", "NEW"), help="compare two digest files")
    args = parser.parse_args(argv)
    if args.compare:
        return compare(*args.compare)
    if not args.engine_dir or not args.out:
        parser.error("--engine-dir and --out are required")

    started = time.time()
    mod = load_engine(args.engine_dir)
    functions = engine_functions(mod)
    sink = Sink()
    hooks = Hooks(mod, sink)
    coverage = Coverage(functions) if args.coverage else None
    hooks.install()  # wraps module attributes; `functions` holds the unwrapped originals
    if coverage:
        coverage.start()

    info = {}
    inputs_run = []
    try:
        if args.only != "b":
            run_full(sink, mod, args.input, args.workdir)
            inputs_run.append("a:full")
            gc.collect()
        if args.only != "a":
            info["fixture_tests"] = run_fixture_tests(sink, mod, args.engine_dir, args.tests_dir)
            inputs_run.append("b")
    finally:
        if coverage:
            coverage.stop()

    result = sink.result()
    tests_dir = args.tests_dir
    files = {"tablea2.csv": args.input}
    if args.only != "a":
        frame_fixtures, modules = fixture_test_modules(tests_dir)
        files.update({"tests/fixtures/" + n: tests_dir / "fixtures" / n for n in frame_fixtures})
        files.update({"tests/" + p.name: p for p in modules})
    full = result.get("a:full")
    unfired = []
    if full is not None:
        for name in HOOKS:
            key = "relate" if name == "relate" else name
            if full["counts"].get(key, 0) == 0:
                unfired.append(name)
    checks = {
        "unfired_on_a": unfired,
        "attribution_mismatch_on_a": None if full is None else full["attribution"].get("mismatch", 0),
        "attribution_unattributed_on_a": None if full is None else full["attribution"].get("unattributed", 0),
    }
    output = {
        "oracle": {"version": ORACLE_VERSION, "hooks": list(HOOKS), "inputs_run": inputs_run},
        "meta": {"engine_file_sha256": sha256_file(Path(args.engine_dir) / ENGINE_FILE),
                 "python": sys.version.split()[0],
                 "inputs_sha256": {k: sha256_file(v) for k, v in sorted(files.items())}},
        "checks": checks,
        "info": info,
        "inputs": result,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    if coverage:
        n, locations, targets, codes = coverage.write(args.coverage, inputs_run)
        print("coverage: %d unreached branch targets of %d (%d locations, %d code objects) -> %s"
              % (n, targets, locations, codes, args.coverage), file=sys.stderr)
    print("oracle: %d inputs, %.0f s, unfired hooks on a:full: %s, attribution mismatches on a:full: %s -> %s"
          % (len(result), time.time() - started, "not run" if full is None else (unfired or "none"),
             checks["attribution_mismatch_on_a"], args.out), file=sys.stderr)
    return 1 if unfired else 0


if __name__ == "__main__":
    sys.exit(main())
