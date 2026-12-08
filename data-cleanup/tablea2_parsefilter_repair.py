#!/usr/bin/env python3
"""Clean the HCD APR Table A2 export and count each stage in its date year.

The loader rejects an export it cannot read as written (a record of the wrong width, a NUL byte, a carriage
return inside a field, text that is not UTF-8), naming the line. The stage engine then resolves eligible filings,
identity, cell ownership and project totals before writing the cleaned CSV, possible typos and the edge decision matrix.
The optional verification CSV records the original row position and filed values of each change. The optional
prefilter CSV copies the frame as loaded, before filing-year and stage rules.
"""

import csv
import functools
import hashlib
import json
from array import array
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from collections import defaultdict, namedtuple
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import NamedTuple
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

# Freed Arrow buffers go back to the OS at once; the default pool (mimalloc) keeps ~300 MB of them.
pa.set_memory_pool(pa.system_memory_pool())

_THIS_DIR = Path(__file__).resolve().parent
# This script lives in data-cleanup/; the CSV data it reads and writes lives at the repo root, where every
# downstream consumer expects it.
_REPO_ROOT = _THIS_DIR.parent


# ---- Stage columns and valid years ----------------------------------------------------------------
# The stage columns, the valid reporting years and the one definition of an active stage cell, used by
# every stage. `maps/build_maps.py` and the tests read these names from this script.

# The income tiers of the 2025 export's CSV columns, from the entitlement stage's front to its back.
INCOME_TIERS = ("ACUTELY_LOW", "EXTREMELY_LOW", "VLOW", "LOW", "MOD")
STAGE_PREFIXES = ("", "BP_", "CO_")
# Reporting years the cleaned file keeps. The single source: maps/build_maps.py imports it and derives YEARS.
VALID_YEARS = range(2018, 2026)
# The stage totals: entitlement, building permit, certificate of occupancy (other forms of readiness).
PHASE_APR_COLS = ["NO_ENTITLEMENTS", "NO_BUILDING_PERMITS", "NO_OTHER_FORMS_OF_READINESS"]

_DATE_COL_OF = {"NO_BUILDING_PERMITS": "BP_ISSUE_DT1", "NO_ENTITLEMENTS": "ENT_APPROVE_DT1",
                "NO_OTHER_FORMS_OF_READINESS": "CO_ISSUE_DT1"}
STAGES = {stage: (prefix, _DATE_COL_OF[count], count)
          for stage, prefix, count in zip(("entitlement", "permit", "completion"), STAGE_PREFIXES, PHASE_APR_COLS)}


def stage_tier_cols(header):
    """{stage prefix: the income-tier columns the header has}: `{p}{tier}_INCOME_{DR,NDR}` for every tier of
    `INCOME_TIERS`, then `{p}ABOVE_MOD_INCOME`. The stage totals are `PHASE_APR_COLS`."""
    present = set(header)
    return {p: [c for c in (*(f"{p}{apr}_INCOME_{part}" for apr in INCOME_TIERS for part in ("DR", "NDR")),
                            f"{p}ABOVE_MOD_INCOME") if c in present]
            for p in STAGE_PREFIXES}


def _cell_values(frame):
    """Every cell as text, a missing cell as None (text can never equal None, so NA != "")."""
    values = frame.astype(object).astype(str).to_numpy(dtype=object)
    values[frame.isna().to_numpy()] = None
    return values


def _is_finite_integral(number):
    """True for a finite Decimal with no fractional part (3, 3.0, -2); False for 3.5, NaN, Infinity."""
    return number.is_finite() and number == number.to_integral_value()


def extract_year_from_date(val):
    """Extract year from date string. Returns year as int or None if invalid/empty."""
    if pd.isna(val):
        return None
    v = str(val).strip()
    if not v or v in ("nan", "None"):
        return None
    if '-' in v and len(v) >= 10 and v[:4].isdigit():
        return int(v[:4])
    if '/' in v and len(parts := v.split('/')) == 3 and len(parts[2]) == 4 and parts[2].isdigit():
        return int(parts[2])
    return None


def safe_int(val):
    """Convert value to int, returning None if not numeric."""
    if pd.isna(val):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _per_distinct_value(columns, function):
    """`function(*cells)` for every row as an object array, evaluated once per distinct row of `columns` (one column,
    or a tuple of equal-length columns). A missing cell is one value, `pd.NA`, and `function` sees `pd.NA` only when
    some cell is missing. Values `pd.factorize` puts in one class (`1`, `1.0`, `True`) are one input."""
    if not isinstance(columns, tuple):
        codes, uniques = pd.factorize(columns)
        results = np.empty(len(uniques) + 1, dtype=object)
        for i, value in enumerate(uniques):
            results[i] = function(value)
        if (codes < 0).any():
            results[-1] = function(pd.NA)              # code -1 (missing) selects the last entry
        return results[codes]
    factorized = [pd.factorize(column) for column in columns]
    rows, inverse = np.unique(np.stack([codes for codes, _ in factorized], axis=1), axis=0, return_inverse=True)
    results = np.empty(len(rows), dtype=object)
    for i, row in enumerate(rows):
        results[i] = function(*(pd.NA if c < 0 else uniques[c] for c, (_, uniques) in zip(row, factorized)))
    return results[inverse.reshape(-1)]


def _safe_int_array(series):
    """`safe_int` of every cell as (values, valid): int64 values and a mask of cells that convert."""
    if series.dtype == "Int64":
        return series.fillna(0).to_numpy(dtype=np.int64), series.notna().to_numpy()
    converted = _per_distinct_value(series, safe_int)
    valid = np.array([v is not None for v in converted], dtype=bool)
    return np.array([0 if v is None else v for v in converted], dtype=np.int64), valid


def _stage_active_cells(df, date_col, count_col, year_ok):
    """The one definition of an active stage cell, for every row at once: (active, date_year), two arrays.
    A stage is active when its count is a positive integer, its date has a recognizable year and the row
    has an integer YEAR (`year_ok`); `date_year` is that year (0 where the date has none)."""
    count, count_ok = _safe_int_array(df[count_col])
    date_year = _per_distinct_value(df[date_col], extract_year_from_date)
    date_ok = np.array([v is not None for v in date_year], dtype=bool)
    date_year = np.array([0 if v is None else v for v in date_year], dtype=np.int64)
    return year_ok & count_ok & (count > 0) & date_ok, date_year


# ---- Edge cases: reading edge_cases.json and writing edge_decision_matrix.csv ---------------------------
# The cases the rows do not decide, settled by hand (high likelihood, research or as reported), and the reviewed date
# readings (category `date-reading`: one record, the date as entered and the date rule 2 reads, no count), and the decided
# planning-id prefixes (category `prefix`: no record, a jurisdiction, a prefix key, an example id, the class and basis), and
# the rows removed as copies of another row (category `row-copy`: two records, the `removed` row and the `kept` row, which
# differ only in the named `field`; no stage and no count).
# One entry per edge case, its counted records under `records`; each record names its row, its stage, the count it publishes and the year
# it counts in (count 0: the record's cell at that stage is not counted). A row is named by its content, never its
# position (RK1): `row_key`, the SHA-256 of its cells outside the geocoder columns (`row_keys`), and `copy`, which of the
# rows with that key it is (1 is the first in export order; copies are interchangeable, so the number only tells them
# apart). `resolve_edge_cases` turns each into the row's position in the export, `src`. The script applies the cases
# after the rules and writes `edge_decision_matrix.csv` from this file, one row per record, the edge case's id repeating;
# the matrix's `record` column holds the line in the export CSV where the record starts, as a text editor numbers it
# (line 1 is the header; `record_start_lines`), headed `Row # (<Mon D> Export)` (`record_header`; MX1).

EDGE_CASES_PATH = _THIS_DIR / "reference" / "edge_cases.json"
EDGE_STAGES = ("entitlement", "permit", "completion")
EDGE_RECORD_FIELDS = ("jurisdiction", "street_address", "apn", "tracking_id", "project_name")
EDGE_MATRIX_COLUMNS = ("edge_case", "old_ids", "category", *EDGE_RECORD_FIELDS, "record", "stage", "count",
                       "year", "filed_count", "note", "decision", "evidence", "url")
DATE_READING = "date-reading"  # the category of an edge case that only supplies the date rule 2 reads
PREFIX = "prefix"  # the category of an edge case that classifies a tracking-id prefix (rule 3); it names no record
ROW_COPY = "row-copy"  # the category of an edge case that removes one row as a copy of another (`row_copy_pairs`); no count
_ROW_KEY_PATTERN = re.compile(r"[0-9a-f]{64}")
_ROW_KEY_CHUNK = 50_000  # rows joined at a time, which bounds the text held while keys are made


def load_edge_cases(path=EDGE_CASES_PATH):
    """The edge cases of `path`, checked: every record names its row (`row_key` and `copy`), a stage, a count of 0 or more
    and, when counted, its year; a `filed_count` (a running total, published count below the filed one) comes with
    `tiers`; and no row's stage appears twice in the file, so no two edge cases can decide one cell differently. A
    `date-reading` case has one record, with the date as entered and the date rule 2 reads, and no count or year: it
    decides no count, so it is outside the one-decision-per-cell check. A `row-copy` case has two records, one with `role`
    `removed` and one `kept`, and the `field` that differs, and no stage, count or year; it too is outside that check. A `prefix` case has no records and a jurisdiction,
    a prefix key, an example id, a class (`PLANNING` or `BUILDING`), a basis and its evidence."""
    with open(path, encoding="utf-8") as f:
        cases = json.load(f)["edge_cases"]
    seen = {}
    for case in cases:
        if case.get("category") == PREFIX:
            if (not case.get("id") or case.get("records") != [] or case.get("class") not in ("PLANNING", "BUILDING")
                    or not all(case.get(k) for k in ("jurisdiction", "prefix", "example", "basis", "evidence"))):
                raise ValueError(f"edge case {case.get('id')!r}: a prefix case has no records and names its jurisdiction, "
                                 f"prefix, example, class (PLANNING or BUILDING), basis and evidence")
            continue
        if not case.get("id") or not case.get("records") or not case.get("decision"):
            raise ValueError(f"edge case {case.get('id')!r} lacks an id, a decision or records")
        if case.get("category") == ROW_COPY:
            records = case["records"]
            if (sorted(str(r.get("role")) for r in records) != ["kept", "removed"]
                    or not all(isinstance(r.get("field"), str) and r["field"] for r in records)
                    or len({r["field"] for r in records}) != 1
                    or any({"stage", "count", "year"} & r.keys() for r in records)):
                raise ValueError(f"edge case {case['id']}: a row-copy case has one removed and one kept record, "
                                 f"both naming the field that differs, and no stage, count or year")
            for record in records:
                if not (isinstance(record.get("row_key"), str) and _ROW_KEY_PATTERN.fullmatch(record["row_key"])):
                    raise ValueError(f"edge case {case['id']}: row_key must be 64 lowercase hex digits")
                if not isinstance(record.get("copy"), int) or isinstance(record["copy"], bool) or record["copy"] < 1:
                    raise ValueError(f"edge case {case['id']}: copy must be 1 or more")
            continue
        for record in case["records"]:
            where = f"edge case {case['id']} record {record.get('row_key')!r} copy {record.get('copy')!r}"
            if not (isinstance(record.get("row_key"), str) and _ROW_KEY_PATTERN.fullmatch(record["row_key"])):
                raise ValueError(f"{where}: row_key must be 64 lowercase hex digits")
            copy = record.get("copy")
            if not isinstance(copy, int) or isinstance(copy, bool) or copy < 1:
                raise ValueError(f"{where}: copy must be 1 or more")
            if record.get("stage") not in EDGE_STAGES:
                raise ValueError(f"{where}: unknown stage {record.get('stage')!r}")
            if case.get("category") == DATE_READING:
                if len(case["records"]) != 1 or {"count", "year"} & record.keys():
                    raise ValueError(f"{where}: a date reading has one record, with no count or year")
                for field in ("date_as_entered", "interpreted_date"):
                    try:
                        datetime.strptime(record[field], "%Y-%m-%d")
                    except (KeyError, TypeError, ValueError):
                        raise ValueError(f"{where}: {field} must be a date (YYYY-MM-DD)") from None
                continue
            count = record.get("count")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise ValueError(f"{where}: count must be 0 or more, got {count!r}")
            if count and not isinstance(record.get("year"), int):
                raise ValueError(f"{where}: a counted record needs its year")
            if "filed_count" in record and not (count and record["filed_count"] > count and "tiers" in record):
                raise ValueError(f"{where}: a running total publishes less than it filed, with its tiers")
            key = record["row_key"], record["copy"], record["stage"]
            if key in seen:
                raise ValueError(f"{where}: its {record['stage']} is also decided by edge case {seen[key]}")
            seen[key] = case["id"]
    return cases


def row_keys(frame):
    """The row key of every row of `frame`, in order: the SHA-256 (hex) of the row's cells outside
    `IDENTITY_IGNORED_COLUMNS`, in column order. A cell is its text as entered (a blank or `NULL` cell, which the loader
    reads alike, is empty), written as its length in characters, a colon and the text, so no two rows with different
    cells join to the same text."""
    columns = []
    for name in frame:
        if name in IDENTITY_IGNORED_COLUMNS:
            continue
        cells = pa.chunked_array([pa.Array.from_pandas(frame[name])])
        columns.append(cells if pa.types.is_string(cells.type) else cells.cast(pa.string()))
    keys = []
    for start in range(0, len(frame), _ROW_KEY_CHUNK):
        parts = []
        for cells in columns:
            part = cells.slice(start, _ROW_KEY_CHUNK).combine_chunks().fill_null("")
            parts.append(pc.binary_join_element_wise(pc.cast(pc.utf8_length(part), pa.string()), part, ":"))
        joined = pc.binary_join_element_wise(*parts, "")
        keys.extend(hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest() for text in joined.to_pylist())
    return keys


def resolve_edge_cases(cases, frame):
    """`cases` with every record's row found in `frame`: each record gains `src`, the 1-based position of its row (the
    `copy`-th row of the frame with its `row_key`, in frame order). A record whose key no row has, or whose copy the
    frame lacks, stops the run naming its edge case; a run never skips a case silently."""
    wanted = {record["row_key"] for case in cases for record in case["records"]}
    rows = {}
    for position, key in enumerate(row_keys(frame), 1):
        if key in wanted:
            rows.setdefault(key, []).append(position)
    resolved = []
    for case in cases:
        records = []
        for record in case["records"]:
            found = rows.get(record["row_key"], [])
            if len(found) < record["copy"]:
                raise ValueError(f"edge case {case['id']}: the export has {len(found)} row(s) with row_key "
                                 f"{record['row_key']}, but the case names copy {record['copy']}")
            records.append({**record, "src": found[record["copy"] - 1]})
        resolved.append({**case, "records": records})
    return resolved


def row_copy_pairs(cases):
    """[(removed src, kept src, field)] of the `row-copy` cases among the resolved edge cases `cases`, in file order.
    A case whose two records resolve to one row stops the run."""
    pairs = []
    for case in cases:
        if case.get("category") != ROW_COPY:
            continue
        by_role = {record["role"]: record for record in case["records"]}
        removed, kept = by_role["removed"]["src"], by_role["kept"]["src"]
        if removed == kept:
            raise ValueError(f"edge case {case['id']}: the removed and the kept record are one row of the export")
        pairs.append((removed, kept, by_role["removed"]["field"]))
    return pairs


def edge_case_counts(cases, positions):
    """The resolved edge cases' records (`resolve_edge_cases`) among `positions`, as the `stage_counts` entries
    `apply_cell_decisions` applies: one entry per edge case and stage, rows (src, entered count, year, the record
    counted at that stage when this one is not), and the running totals it publishes."""
    wanted = set(int(p) for p in positions)
    entries = {}
    for case in cases:
        if case.get("category") in (DATE_READING, ROW_COPY):
            continue  # it supplies a date (`date_readings`) or removes a copy (`row_copy_pairs`), no count
        # a record the case does not count names the record it counts at that stage, so a differing count is logged
        counted = {}
        for record in case["records"]:
            if record["count"]:
                counted.setdefault(record["stage"], record["src"])
        for record in case["records"]:
            if record["src"] not in wanted:
                continue
            entry = entries.setdefault((case["id"], record["stage"]), {
                "stage": record["stage"], "case_id": case["id"], "rows": [], "published": [], "source": case["id"]})
            entered = record.get("filed_count", record["count"])
            counted_on = None if record["count"] else counted.get(record["stage"])
            entry["rows"].append((record["src"], entered, record.get("year"), counted_on))
            if "filed_count" in record:
                entry["published"].append((record["src"], record["stage"], record["count"], record["tiers"],
                                            case["id"]))
    return tuple(entries.values())


def record_header(input_path):
    """The header of the matrix's record column for the export at `input_path`: `Row # (<Mon D> Export)` when the file's
    SHA-256 is `EXPORT_SHA256` (the export of `EXPORT_DATE`), else `Row # (<file name>)`, so line numbers are never labelled
    with the date of another export. The column holds the line in the export CSV where the record starts, as a text
    editor numbers it (line 1 is the header) (MX1)."""
    digest = hashlib.sha256()
    with open(input_path, "rb") as f:
        while block := f.read(1 << 20):
            digest.update(block)
    if digest.hexdigest() != EXPORT_SHA256:
        return f"Row # ({Path(input_path).name})"
    date = datetime.strptime(EXPORT_DATE, "%Y-%m-%d")
    return f"Row # ({date:%b} {date.day} Export)"


def record_start_lines(path, positions):
    """{position: line} for each of `positions` (1-based data-row positions as the loader counts them: blank lines hold
    no record and are skipped, as in `_check_structure`): the 1-based physical line of the file at `path` on which that
    record starts, as a text editor numbers it (line 1 is the header; a quoted field with line breaks spans several
    lines). One pass; a position the file lacks stops the run."""
    wanted = set(positions)
    found = {}
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh, strict=True)
        next(reader)
        position, start = 0, reader.line_num + 1
        for fields in reader:
            if fields:
                position += 1
                if position in wanted:
                    found[position] = start
            start = reader.line_num + 1
    if missing := wanted - found.keys():
        raise ValueError(f"{path} has no record at position {min(missing)}")
    return found


def edge_matrix_rows(cases, header, lines):
    """`edge_decision_matrix.csv`'s rows: one per record, the edge case's id repeating (DS1). `cases` are resolved
    (`resolve_edge_cases`); `header` is the record column's (`record_header`); `lines` maps each record's `src` to the
    line of the export where it starts (`record_start_lines`)."""
    for case in cases:
        if case.get("category") == PREFIX:
            yield {"edge_case": case["id"], "old_ids": "", "category": PREFIX, "jurisdiction": case["jurisdiction"],
                   "tracking_id": case["prefix"], "note": f"prefix {case['prefix']}, e.g. {case['example']}",
                   "decision": f"{case['class']}, basis {case['basis']}", "evidence": case["evidence"],
                   "url": " ".join(case.get("url", ()))}
            continue
        for record in case["records"]:
            yield {"edge_case": case["id"], "old_ids": " ".join(case.get("old_ids", ())),
                   "category": case.get("category", ""), **{k: record.get(k, "") for k in EDGE_RECORD_FIELDS},
                   header: lines[record["src"]], "stage": record.get("stage", ""),
                   "count": record.get("count", ""),
                   "year": record.get("year", ""), "filed_count": record.get("filed_count", ""),
                   "note": record.get("note") or (f"date as entered {record['date_as_entered']}, read as "
                                                  f"{record['interpreted_date']}" if case.get("category") == DATE_READING
                                                  else ("removed as a copy of the kept row" if record["role"] == "removed" else "kept; the removed row copies it")
                                                  if case.get("category") == ROW_COPY else ""),
                   "decision": case["decision"], "evidence": case.get("evidence", ""),
                   "url": " ".join(case.get("url", ()))}


# ---- Identity (P3-P4): do two housing records name one unit ---------------------------------------------
# The one definition site of identity: the missing-information predicates, the permit key, the parcel and
# address relations, the context builder, the pair verdict, the project-number census (rule 3), rule 3
# and `build_row_identity`. The cases are `tests/fixtures/identity_cases.json`.

# ---------------------------------------------------------------------------
# Missing-information predicates
# ---------------------------------------------------------------------------

def _norm_str(val):
    if pd.isna(val):
        return ""
    s = str(val).strip()
    if not s or s.lower() in {"nan", "none"}:
        return ""
    return s.upper()


# Follows from the data: an APN or tracking id whose text is one of these tokens (any case) is
# missing information, not an identifier, the same as a blank one. The text stays in the output;
# every identity comparison goes through `_norm_id` / `_norm_key` and sees it as blank.
# Tokens are compared compact (upper-case letters and digits only), so N/A, N-A and n.a. are one.
_MISSING_ID_TOKENS = frozenset({"NA", "NONE", "NULL"})
_WEAK_ID_COLS = ("APN", "JURS_TRACKING_ID")


@functools.lru_cache(maxsize=None, typed=True)  # pair checks re-read both records; cleared per jurisdiction
def _is_missing_token(text):
    """True when `text` is a missing-information token (N/A, NA, None, NULL, any case or punctuation)."""
    return re.sub(r"[^A-Z0-9]", "", str(text).upper()) in _MISSING_ID_TOKENS


def _norm_id(val):
    """`_norm_str` of an APN / tracking id, with a missing-information token as empty."""
    text = _norm_str(val)
    return "" if _is_missing_token(text) else text


def _norm_key(col, value):
    """`_norm_str`, except that a finite integral YEAR becomes its integer text ("2023.0" -> "2023")
    and an APN / tracking id token that means missing becomes empty (`_norm_id`)."""
    text = _norm_id(value) if col in _WEAK_ID_COLS else _norm_str(value)
    if col == "YEAR" and text:
        try:
            number = Decimal(text)
        except InvalidOperation:
            return text
        if _is_finite_integral(number):
            return str(int(number))
    return text


# Tracking-id placeholders (openspec identity item 1): the missing tokens plus the words and numbers
# jurisdictions type where no permit exists. The literal APN placeholder is a tenfold nine.
_TRACKING_PLACEHOLDERS = _MISSING_ID_TOKENS | {"SFR", "ADU", "99999", "0"}
_APN_PLACEHOLDERS = frozenset({"9999999999"})

# Exponent text and date formats are evidence of a damaged identifier.
_EXCEL_SCIENTIFIC = re.compile(r"\dE\+\d")
_EXCEL_MDY = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_EXCEL_YMD = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")
_EXCEL_DMON = re.compile(r"^\d{1,2}-(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)$")


def _text_stripped(value):
    """The cell as stripped text; a missing cell is the empty string."""
    return _text_raw(value).strip()


class _UnionFind:
    """Disjoint sets of hashable items; an item is its own set until joined. `find` halves the path."""

    def __init__(self):
        self.parent = {}

    def find(self, x):
        parent = self.parent
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(self, a, b):
        """Join a's set into b's: a's root points at b's root."""
        self.parent[self.find(a)] = self.find(b)


def _is_excel_date(text):
    return bool(_EXCEL_MDY.match(text) or _EXCEL_YMD.match(text) or _EXCEL_DMON.match(text))


# ---------------------------------------------------------------------------
# Permit key
# ---------------------------------------------------------------------------

# Ids split on `; / & : |`, newline and AND, and on a comma outside the thousands shape `29,064`.
_SPLIT_ID = re.compile(r"[;/&:|\n\r]|\bAND\b|(?<!\d),|,(?!\d{3}\b)")
# Convention 19: other whitespace (a newline still splits, item 2) splits an id field only between two id-like words (letters with 4 or
# more digits, or a hyphenated id), so lot ids such as `TR 28943 L15-` stay whole.
_ID_LIKE_WORD = re.compile(r"[A-Z]+\d{4,}[A-Z0-9]*|(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)+")  # a hyphenated id holds a digit
# A designator standing alone with one short number (`Bldg 4`, `Lot 17`, `#4`) is not a permit number. The id
# `BLDG-20-02580` has two numbers, so it is not one. JUDGMENT, not ruled (the openspec says "short"): at most
# 3 digits. tablea2.csv holds 234 such ids of 1-3 digits and 37 of 4 or more (`BLDG-2202264`, `BLDG-24611`,
# `SP-1185`), which read as permit numbers (`t1/data_shapes.out`, `t1/data_shapes2.out`).
_DESIGNATOR_MAX_DIGITS = 3
_DESIGNATOR_ALONE = re.compile(r"^(?:LOT|UNIT|APT|SPACE|SPC|SP|STE|BLDG|#)\s*[-:.]?\s*\d{1,%d}$" % _DESIGNATOR_MAX_DIGITS)
# rule 3: a letters-only prefix (`BP `, `BCB`, `Permit No. `) is formatting.
# Letters-only words may be separated from the number by `#` (`Permit # B-24-22`, `ADU #20-0131`).
_LETTER_PREFIX = re.compile(r"^(?:[A-Z.#]+[\s\-_.]*)+(?=\d)")
# Item 2: a word of letters only (`ADU`, `Dr`, `Detached`) is dropped wherever it stands in the token.
_LETTERS_ONLY_WORD = re.compile(r"(?<![A-Z0-9])[A-Z]+(?![A-Z0-9])")
_NUMBER_RUN = re.compile(r"\d+")
_FLOOR_AREA = re.compile(r"(?<![A-Z0-9])\d[\d,.]*\s?(?:SQFT|SF|SQ\.?\s?FT)\b\.?")
_YEAR_THEN_RUN = re.compile(r"^(\d+)([^A-Z0-9]+)(\d+)")


_ALL_CODES = object()


def _split_tokens(text):
    for part in _SPLIT_ID.split(text):
        words = re.sub(r"[()]", " ", part).split()  # parentheses do not hide an id-like word
        if not words:
            yield part
            continue
        group = [words[0]]
        for word in words[1:]:
            if _ID_LIKE_WORD.fullmatch(group[-1]) and _ID_LIKE_WORD.fullmatch(word):
                yield " ".join(group)
                group = [word]
            else:
                group.append(word)
        yield " ".join(group)


def _inner_code(token, match):
    """rule 3: a letters-only word between hyphens after a digit (`PDS2020-RESPRI-000289`) is part of the number."""
    return (re.search(r"\d[\s\-.]+$", token[:match.start()]) is not None
            and re.match(r"[\s\-.]+\d", token[match.end():]) is not None)


def _key_prefix(key):
    """The letters-only prefix of a permit key (a two-form key from a stub has none)."""
    return key[2] if len(key) > 2 else ""


def _prefix_compatible(first, second):
    """rule 3 (Revision 116): a letters-only prefix difference is formatting only when one side has no prefix, one
    prefix contains the other (`BLDG` / `BLDGR`), or they differ by one letter (a substitution, an insertion, a
    deletion or a swap of two neighbours: `BFT` / `BF`, `SRP` / `SPR`). Entirely different prefixes are different
    series."""
    if not first or not second or first == second or first in second or second in first:
        return True
    if abs(len(first) - len(second)) > 1:
        return False
    if len(first) == len(second):
        diff = [i for i in range(len(first)) if first[i] != second[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and first[diff[0]] == second[diff[1]] and first[diff[1]] == second[diff[0]])
    short, long_ = sorted((first, second), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


# Cached: the forms read only the token, the codes (a frozenset, or the `_ALL_CODES` sentinel, which compares by
# identity) and import-time patterns, and the result is a tuple of text. Every pair check re-reads both permits.
@functools.lru_cache(maxsize=None)
def _token_forms(token, drop_codes=()):
    """(compact, numeric, prefix) of one permit token, or None when the token is not a permit number. `prefix` is
    its letters before the first digit; two tokens match only when a form is equal and the prefixes are compatible.
    Two tokens are equal when either form is equal: `compact` is the token without separators;
    `numeric` strips the leading zeros of every numeric run and writes a leading year run (2-digit 18-25
    or 4-digit 2018-2025, followed by a separator and a further run) as 4 digits."""
    token = token.strip()
    if not token or re.sub(r"[^A-Z0-9]", "", token) in _TRACKING_PLACEHOLDERS:
        return None
    if _DESIGNATOR_ALONE.match(token) or not re.search(r"\d", token):
        return None
    prefix = re.sub(r"[^A-Z]", "", re.match(r"[^0-9]*", token).group())
    token = _LETTERS_ONLY_WORD.sub(
        lambda m: m.group() if _inner_code(token, m) and not (drop_codes is _ALL_CODES or m.group() in drop_codes)
        else " ", token).lstrip(" -_.#")
    token = _LETTER_PREFIX.sub("", token)
    compact = re.sub(r"[^A-Z0-9]", "", token)
    lead = _YEAR_THEN_RUN.match(token)
    if lead and ((len(lead.group(1)) == 2 and 18 <= int(lead.group(1)) <= 25)
                 or (len(lead.group(1)) == 4 and 2018 <= int(lead.group(1)) <= 2025)):
        year = lead.group(1) if len(lead.group(1)) == 4 else "20" + lead.group(1)
        token = year + token[lead.end(1):]
    numeric = re.sub(r"[^A-Z0-9]", "", _NUMBER_RUN.sub(lambda m: m.group().lstrip("0") or "0", token))
    return compact, numeric, prefix


class _KeySet:
    """Permit keys matched by either form, in O(1). `drop_codes`: inner codes that are record-type labels."""
    __slots__ = ("compact", "numeric", "drop_codes")

    def __init__(self, keys=(), drop_codes=frozenset()):
        self.drop_codes = drop_codes
        keys = tuple(keys)
        self.compact, self.numeric = {}, {}
        for k in keys:
            self.compact.setdefault(k[0], set()).add(_key_prefix(k))
            self.numeric.setdefault(k[1], set()).add(_key_prefix(k))

    def has(self, key, prefix_rule="compatible"):
        """`key` is in the set. `prefix_rule` (rule 3): `any`, a letters-only prefix difference is formatting (one
        street address and one valid APN); `identical`, the prefixes must be equal (a different series);
        `compatible`, the context-free predicate `_prefix_compatible` (Revision 116)."""
        same = {"any": lambda first, second: True, "identical": lambda first, second: first == second,
                "compatible": _prefix_compatible}[prefix_rule]
        return (any(same(_key_prefix(key), p) for p in self.compact.get(key[0], ()))
                or any(same(_key_prefix(key), p) for p in self.numeric.get(key[1], ())))

    def __contains__(self, key):
        return self.has(key)


def permit_key(value, project_numbers=(), drop_codes=frozenset()):
    """The permit keys of a tracking id: a tuple of (compact, numeric) forms, one per token, in order and
    without repeats. A missing-information cell, a designator token and a token whose key is in
    `project_numbers` (an iterable of keys of this function) are left out; `()` is a missing permit."""
    text = _text_stripped(value).upper()
    if not text or _is_excel_date(text) or _EXCEL_SCIENTIFIC.search(text):
        return ()
    projects = project_numbers if isinstance(project_numbers, _KeySet) else _KeySet(project_numbers)
    codes = drop_codes if drop_codes is _ALL_CODES else frozenset(drop_codes) | projects.drop_codes
    keys = []
    for token in _split_tokens(text):
        forms = _token_forms(token, codes)
        # rule 3 (S4 task 3): a token is a project number only with the project number's own prefix
        if forms is not None and forms not in keys and not projects.has(forms, "identical"):
            keys.append(forms)
    return tuple(keys)


def permit_relation(keys_a, keys_b, prefix_rule="compatible", overlap_differs=True):
    """`equal` when a key of one side equals a key of the other (either form) and one side's keys are all on
    the other side (rule 3), `missing` when a side has none, else `differs`.

    `prefix_rule` (rule 3): `any` makes every letters-only prefix difference formatting and `identical` makes it a
    different permit; `relate` passes `any` only for two records at one street address with a house number and one
    valid APN. The default `compatible` is the context-free predicate `_prefix_compatible`. `overlap_differs` (rule 3): a shared id with an id on each side that the other lacks is
    two projects; `relate` passes True within one filing, and across filings only when both records hold one
    stage with different dates. The defaults are the context-free comparison."""
    if not keys_a or not keys_b:
        return "missing"
    other, own = _KeySet(keys_b), _KeySet(keys_a)
    if not any(other.has(key, prefix_rule) for key in keys_a):
        return "differs"
    # rule 3: a shared id with an id on each side that the other lacks is two projects under one permit
    # (`BIR24-003597; CDSU22-00024` against `BIR24-003597; CDSU24-00016`); a subset stays equal
    if (overlap_differs and any(not other.has(key, prefix_rule) for key in keys_a)
            and any(not own.has(key, prefix_rule) for key in keys_b)):
        return "differs"
    return "equal"


def _key_text(key):
    """A permit key as one string, its letters-only prefix and its compact form."""
    return _key_prefix(key) + key[0]


def _one_character_apart(first, second):
    """True when the two texts differ by exactly one inserted, deleted or substituted character."""
    if first == second or abs(len(first) - len(second)) > 1:
        return False
    if len(first) == len(second):
        return sum(x != y for x, y in zip(first, second)) == 1
    short, long_ = sorted((first, second), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _project_name_key(value, project_numbers, address=""):
    """rule 3: a word of a PROJECT_NAME holding both a letter and a digit (`B2207-232`, `(PEN19-0110)`) is a
    permit id, equality evidence only. A digits-only word (`1-4`) and plain words are not."""
    keys = []
    street = re.sub(r"\s+", "", _text_stripped(address).upper())
    # rule 3: digits followed by SF, SQFT or SQ FT are a floor area (`440SQFT`, `1728 SF`), not an id
    for word in _FLOOR_AREA.sub(" ", _text_stripped(value).upper()).split():
        word = word.strip("()[]{}<>,;.:\"'")
        # a word that is the start of the record's own street address (`1502BRAEBURN WAY`) is not an id
        # rule 3: letters and at least 3 digits; zoning codes (`rule 7`, `MU-2`, `R-13`) are not ids
        if re.search(r"[A-Z]", word) and len(re.findall(r"\d", word)) >= 3 and not street.startswith(word):
            keys.extend(key for key in permit_key(word, project_numbers) if key not in keys)
    return tuple(keys)


# ---------------------------------------------------------------------------
# Parcel relation
# ---------------------------------------------------------------------------

# P6 (Diego, 2026-11-27): designator words and prose in the APN field are damage.
# Prefixes and suffixes on parcel numbers are valid, and validity has no length cutoff.
_APN_DESIGNATOR_WORD = re.compile(r"\b(?:TBDLOT|LOT|TBD|BLDG|APT|UNIT|STE|SP|SPACE)(?=\b|\d)")
_APN_LETTER_WORD = re.compile(r"[A-Z]{3,}")


@functools.lru_cache(maxsize=None, typed=True)  # pair checks re-read both records; cleared per jurisdiction
def _apn_digits(text):
    return re.sub(r"\D", "", text).lstrip("0")


def apn_has_exponent_text(apn):
    """Recognize the exponent text the export sometimes holds in a parcel field."""
    return _EXCEL_SCIENTIFIC.search(_text_stripped(apn).upper()) is not None


@functools.lru_cache(maxsize=None, typed=True)  # pair checks re-read both records; cleared per jurisdiction
def parcel_state(apn):
    """Read the entered APN as usable, missing (digitless, all-zero or placeholder), or damaged."""
    text = _text_stripped(apn).upper()
    if text in _APN_PLACEHOLDERS or not re.sub(r"\D", "", text).strip("0"):
        return "missing"
    if (apn_has_exponent_text(text) or _is_excel_date(text) or "/" in text
            or _APN_DESIGNATOR_WORD.search(text) or (_APN_LETTER_WORD.search(text) and re.search(r"\s", text))):
        return "unknown"
    return "ok"


def _same_parcel(left, right):
    """Equal digits, or one is the other with a `000` or `0000` suffix (`030610113` = `306101130000`)."""
    return (left == right or any(left == right + z or right == left + z for z in ("000", "0000")))


def parcel_relation(a_apn, a_prior, b_apn, b_prior):
    """`equal` / `differs` over the usable APNs (the APN and the prior APN of each side; digits only,
    leading zeros ignored, a `000` suffix tolerated); `missing` when neither side has a usable or damaged
    APN; else `unknown`. Equal parcels alone never link two records (see `relate`)."""
    usable, states = [], []
    for apn, prior in ((a_apn, a_prior), (b_apn, b_prior)):
        parts = [(v, parcel_state(v)) for v in (apn, prior)]
        usable.append([_apn_digits(_text_stripped(v).upper()) for v, s in parts if s == "ok"])
        states.append({s for _, s in parts})
    if usable[0] and usable[1]:
        if any(_same_parcel(x, y) for x in usable[0] for y in usable[1]):
            return "equal"
        # item 4(B): a damaged APN on either side leaves the parcels unknown, whatever the prior APNs say
        return "unknown" if "unknown" in (parcel_state(a_apn), parcel_state(b_apn)) else "differs"
    return "missing" if all("unknown" not in s and "ok" not in s for s in states) else "unknown"


# ---------------------------------------------------------------------------
# Address relation
# ---------------------------------------------------------------------------

_COMPASS = {"N": "N", "NORTH": "N", "S": "S", "SOUTH": "S", "E": "E", "EAST": "E", "W": "W", "WEST": "W",
            "NE": "NE", "NORTHEAST": "NE", "NW": "NW", "NORTHWEST": "NW",
            "SE": "SE", "SOUTHEAST": "SE", "SW": "SW", "SOUTHWEST": "SW"}
# USPS Publication 28 street suffixes (the common ones), each to its standard abbreviation.
_SUFFIX = {}
for _canonical, _words in (
        ("ST", ("ST", "STREET", "STR")), ("AVE", ("AVE", "AV", "AVENUE")), ("RD", ("RD", "ROAD")),
        ("DR", ("DR", "DRIVE")), ("LN", ("LN", "LANE")), ("CT", ("CT", "COURT")), ("PL", ("PL", "PLACE")),
        ("BLVD", ("BLVD", "BOULEVARD")), ("CIR", ("CIR", "CIRCLE", "CICLE")), ("TER", ("TER", "TERRACE")),
        ("TRL", ("TRL", "TRAIL")), ("WAY", ("WAY", "WY")), ("LOOP", ("LOOP",)), ("PKWY", ("PKWY", "PARKWAY")),
        ("HWY", ("HWY", "HIGHWAY")), ("SQ", ("SQ", "SQUARE")), ("ALY", ("ALY", "ALLEY")),
        ("PLZ", ("PLZ", "PLAZA")), ("CV", ("CV", "COVE")), ("XNG", ("XNG", "XING", "CROSSING")),
        ("EXT", ("EXT", "EXTENSION")), ("FWY", ("FWY", "FREEWAY")), ("EXPY", ("EXPY", "EXPRESSWAY")),
        ("CYN", ("CYN", "CANYON")), ("PATH", ("PATH",)), ("ROW", ("ROW",)), ("RUN", ("RUN",)), ("WALK", ("WALK",))):
    for _word in _words:
        _SUFFIX[_word] = _canonical
# Convention 16: the one explicit misspelling read as its suffix; a pair that differs by it logs `address_suffix_entry`.
_MISSPELLED_SUFFIX = re.compile(r"\bCICLE\b")
# A house number of at least this many nines is a placeholder (`999999 SEE DESCRIPTION`). JUDGMENT, not ruled:
# tablea2.csv holds 149 `999999 SEE DESCRIPTION`, 158 `999999` in all, 18 `9999` (9 of them `TO BE
# ASSIGNED`), 1 `99999` and 67 `999` (`t1/data_shapes2.out`).
_PLACEHOLDER_NINES = 5
# P5 (Diego, 2026-11-27): these phrases declare the street missing regardless of any leading number.
_PLACEHOLDER_ADDRESS_PHRASE = re.compile(
    r"\b(?:TO\s+BE\s+ASSIGNED|TBD|NOT\s+ASSIGNED|NO\s+ASSIGNED|NO\s+ADDRESS|UNKNOWN|NONE\s+ASSIGNED)\b"
)
# Designator words; the value that follows is compared, not the word (`#A` equals `UNIT A`).
_DESIGNATORS = frozenset({"UNIT", "APT", "APARTMENT", "STE", "SUITE", "SPACE", "SPC", "SP", "LOT", "BLDG",
                          "BUILDING", "VILLA", "TRLR", "TRAILER", "#"})
_DESIGNATOR_PATTERN = "|".join(sorted(map(re.escape, _DESIGNATORS - {"#"})))
# P4 (Diego, 2026-11-27): a whole cell containing only a short designator has no street.
_DESIGNATOR_ADDRESS_ALONE = re.compile(
    r"(?:\s*(?:#|" + _DESIGNATOR_PATTERN + r"))+"
    r"\s*(?:[-:.]\s*)?\d{1,%d}" % _DESIGNATOR_MAX_DIGITS
)

# P1 (Diego, 2026-11-27): a no-digit location with a connector and at least two suffix words is an address.
_INTERSECTION_CONNECTOR = re.compile(r"\b(?:AND|AT)\b|[&@/]")
_INTERSECTION_WORD = re.compile(r"[A-Z]+")
_CORNER_QUALIFIER = re.compile(
    r"^(?:(?:SEC|NEC|NWC|SWC)(?: OF)?|"
    r"(?:(?:(?:N(?:ORTH)?|S(?:OUTH)?)[ /-]?(?:EAST|WEST)|[NS][ /-][EW]|NE|NW|SE|SW) )?CORNER(?: OF)?|"
    r"(?:(?:NE|NW|SE|SW) )?INTERSECTION OF) "
)
# Revision 39: keep positional language, unit letters, locality tails and multi-street descriptions in the key.
_LOCATION_TAIL = re.compile(r"[,#]|\b(?:IN THE|" + _DESIGNATOR_PATTERN + r")\b")
_RELATIVE_LOCATION = re.compile(r"\b(?:BETWEEN|OF|OFF|NEAR|ALONG|MILE)\b")
_DESCRIPTION_CONNECTOR = re.compile("(" + _INTERSECTION_CONNECTOR.pattern + ")")
# P3 uses at least three adjoining letters. Ordinals such as 5TH remain street names.
_GLUED_HOUSE_NUMBER = re.compile(r"^(\d+)(?=[A-Z]{3})")
_HOUSE_NUMBER_PREFIX = re.compile(r"^[^A-Z0-9]+(?=\d)")  # any leading punctuation before the house number
# Convention 9: a fraction after the number (`5418 1/2`) belongs to the house number.
_HOUSE_NUMBER = r"\d+(?: \d/\d)?[A-Z]?"
_HOUSE_NUMBER_RUN = re.compile(_HOUSE_NUMBER)
# Convention 18: a city, state or zip tail after a trailing unit number.
_LOCALITY_TAIL = re.compile(r"(?:[A-Z]+ )*(?:[A-Z]{2}|\d{5}(?:-\d{4})?|[A-Z]{2} \d{5}(?:-\d{4})?)")
_COORDINATE_PAIR = re.compile(r"-?\d{1,2}\.\d{3,}\s*,\s*-?\d{2,3}\.\d{3,}")
# Convention 25 (C7 settlement, 2026-11-30), address cleanup shapes.
_GLUED_HALF = re.compile(r"^(\s*\d{2,})1/2(?=[A-Za-z])(.*)$", re.S)   # (g) `8221/2STolandSt`
_CAMEL_BREAK = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STATE_ZIP_TAIL = re.compile(r"(?:[A-Z]{2})?\s*(?:\d{5}(?:-\d{4})?)?")        # (a) the last comma segment `CA`, `CA 95648`, `95648`
_AMPERSAND_LETTER = re.compile(r"\b([A-Z]+)\s*&\s*([A-Z])(?=\s*(?:,|$))")  # (h) `ST & A`
_ALT = lambda words: "|".join(sorted(map(re.escape, words), key=len, reverse=True))
_DIRECTION_COMMA = re.compile(r"^(\d+[A-Z]?)\s+(" + _ALT(_COMPASS) + r")\s*,\s*(?=[A-Z]{2})")  # (f) `14282 W, Monterey`
# (c) `1) address - 1001 sumner ave` keeps 1001; `[ADU: 123 Main St]` keeps 123
_LEADING_LABEL = re.compile(r"^\s*(?:\d{1,2}\)\s*(?:[A-Z ]+[-:]\s*)?|\[[A-Z ]+:\s*)(?=\d)")
_SUFFIX_COMMA_LETTER = re.compile(r"^(\d+[A-Z]?)\s+(" + _ALT(_SUFFIX) + r")\s*,\s*([A-Z])(?=\s*(?:,|$))")  # (i) `34633 Ave, H`


@dataclass(frozen=True)
class _Address:
    numbers: frozenset | None   # house numbers (a range `12-16` is its two ends); None when there is none
    predir: str
    name: tuple
    suffix: str
    postdir: str
    designators: tuple
    text: str                   # the whole normalized text, compared when there is no house number
    intersection: tuple | None = None  # order-independent pair of normalized streets for a plain crossing
    fused_street: bool = False         # one unseparated street token after a glued house number
    number_interval: tuple[int, int] | None = None  # continuous hyphen range for P7
    link_numbers: frozenset | None = None  # every house number of a `;` address list, for rule 10 membership
    designator_kinds: tuple = ()  # parallel to `designators`: the kind word (`UNIT`, `BLDG`, ...) or `#`
    leftover: bool = False  # words after the suffix that no rule read (a misspelled suffix, a stray word)
    dirs: frozenset = frozenset()  # every directional of the street, before or after the name
    locality_tail: bool = False  # comma form ending in a state or zip segment, no suffix word: the name may end in the city (25a)
    listing: str | None = None  # convention 21: a `;` list whose first address is incomplete, compared as written

    @property
    def direction(self):
        """The street's directionals wherever they stand (before or after the name), as one text, or ''."""
        return ",".join(sorted(self.dirs))

    def matches_fused_street(self, other):
        """Compare a fused spelling to the other address's street roles."""
        if not self.fused_street:
            return False
        fused = "".join((self.predir, *self.name, self.postdir))
        name = "".join((other.predir, *other.name))
        if not fused.startswith(name):
            return False
        ending = fused[len(name):]
        if not ending.endswith(other.postdir):
            return False
        suffix = ending.removesuffix(other.postdir)
        return _SUFFIX.get(suffix, suffix) == other.suffix


_KIND = {"UNIT": "UNIT", "APT": "APT", "APARTMENT": "APT", "STE": "STE", "SUITE": "STE", "SPACE": "SPACE",
         "SPC": "SPACE", "SP": "SPACE", "LOT": "LOT", "BLDG": "BLDG", "BUILDING": "BLDG", "VILLA": "VILLA",
         "TRLR": "TRLR", "TRAILER": "TRLR"}


def _pull_designators(tokens, kinds=None):
    """(designator values, the other tokens). A run of designator words (`Unit: UNIT A`) takes the one value
    after it. `kinds`, when given, receives the kind of each: the last designator word of the run that is not the
    `#` sign, or `#` (which equals any kind: `Unit #B` = `#B`, `BLDG D` = `#D`)."""
    tokens = [t.lstrip("-") for t in tokens if t.lstrip("-")]  # `-BUILDING 7` is `BUILDING 7`
    values, rest, i = [], [], 0
    while i < len(tokens):
        if tokens[i] in _DESIGNATORS:
            j = i + 1
            while j < len(tokens) and tokens[j] in _DESIGNATORS:
                j += 1
            if j < len(tokens):
                values.append(tokens[j])
                if kinds is not None:
                    named = [t for t in tokens[i:j] if t != "#"]
                    kinds.append(_KIND.get(named[-1], "#") if named else "#")
            i = j + 1
        else:
            rest.append(tokens[i])
            i += 1
    return values, rest


def _intersection_street(words):
    """Normalize the suffix and directional roles without changing a street's name."""
    if len(words) >= 3 and words[0] in _COMPASS:
        words[0] = _COMPASS[words[0]]
    if words[-1] in _SUFFIX:
        words[-1] = _SUFFIX[words[-1]]
    elif len(words) >= 3 and words[-2] in _SUFFIX and words[-1] in _COMPASS:
        words[-2] = _SUFFIX[words[-2]]
        words[-1] = _COMPASS[words[-1]]
    elif words[0] in _SUFFIX:  # "Avenue D"
        words[0] = _SUFFIX[words[0]]
    return tuple(words)


def _normalize_location_text(text):
    """Normalize street parts while retaining description order and the entered locality or unit."""
    tail = _LOCATION_TAIL.search(text)
    street_text = text[:tail.start()] if tail else text
    parts = _DESCRIPTION_CONNECTOR.split(street_text)
    for i in range(0, len(parts), 2):
        words = parts[i].split()
        parts[i] = " ".join(_intersection_street(words) if len(words) >= 2 else words)
    if tail:
        parts.append(text[tail.start():])
    return " ".join(part for part in parts if part)


def _intersection_streets(text):
    """Sort the normalized parts of a plain crossing. Descriptions keep their full text."""
    text = _CORNER_QUALIFIER.sub("", text)
    if _LOCATION_TAIL.search(text) or _RELATIVE_LOCATION.search(text):
        return None
    street_parts = [part.split() for part in _INTERSECTION_CONNECTOR.split(text)]
    if len(street_parts) != 2 or not all(
            len(words) >= 2 and any(word in _SUFFIX for word in words) for words in street_parts):
        return None
    # "Oak St Pine Ave and Elm Rd" holds more than two street names.
    if any(words[-1] in _SUFFIX and any(word in _SUFFIX for word in words[1:-2]) for words in street_parts):
        return None
    return tuple(sorted(_intersection_street(words) for words in street_parts))


def _locality_follows_direction(text):
    """25(f): in `1715 S ,SACRAMENTO,CA` the segment after the comma is the city (no suffix word, a state or zip
    after it), so the lone letter before the comma is the street name, not a directional."""
    match = _DIRECTION_COMMA.match(text)
    if match is None:
        return False
    segments = [t.strip() for t in text[match.end():].split(",")]
    return (len(segments) >= 2 and not any(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", segments[0]))
            and _STATE_ZIP_TAIL.fullmatch(segments[-1]) is not None and bool(segments[-1]))


def _first_address_complete(part):
    """Convention 21: a house number, a street name and a suffix word."""
    words = re.findall(r"[A-Z0-9]+", part.upper())
    rest = words[1:]
    return (bool(words) and re.fullmatch(r"\d+[A-Z]?", words[0]) is not None
            and any(w in _SUFFIX for w in rest)
            and any(not w.isdigit() and w not in _SUFFIX and w not in _COMPASS for w in rest))


def _parse_address(raw, unit_letters=False):
    """Read a street address or a qualifying no-digit location. Missing information returns None."""
    return _parse_address_text(_text_stripped(raw), unit_letters)


# Cached: the parse reads only the text and import-time constants, and `_Address` is frozen. A run parses the
# same addresses millions of times (pair checks re-read both records).
@functools.lru_cache(maxsize=None)
def _parse_address_text(entered, unit_letters):
    """`_parse_address` of text already stripped."""
    half = _GLUED_HALF.match(entered)
    if half:  # (g) an Excel-glued `NNN1/2` reads `NNN 1/2`, and the camel-case words after it are split
        entered = f"{half.group(1)} 1/2 " + _CAMEL_BREAK.sub(" ", half.group(2))
    text = entered.upper()
    if _PLACEHOLDER_ADDRESS_PHRASE.search(text) or _COORDINATE_PAIR.fullmatch(text):
        return None
    if not re.search(r"\d", text):
        if (not _INTERSECTION_CONNECTOR.search(text)
                or sum(word in _SUFFIX for word in _INTERSECTION_WORD.findall(text)) < 2):
            return None
        text = " ".join(text.replace(".", "").replace("'", "").split())
        intersection = _intersection_streets(text)
        if intersection is None:
            text = _normalize_location_text(text)
        return _Address(None, "", (), "", "", (), text, intersection)
    if _DESIGNATOR_ADDRESS_ALONE.fullmatch(text):
        return None
    text = _LEADING_LABEL.sub("", text)  # (c) a numbered or bracketed label keeps the address that follows
    prefix = _HOUSE_NUMBER_PREFIX.match(text)
    if prefix:
        if text.startswith("("):
            text = text.removesuffix(")")
        text = text[prefix.end():]
    if not _locality_follows_direction(text):
        text = _DIRECTION_COMMA.sub(r"\1 \2 ", text)  # (f)
    text = _SUFFIX_COMMA_LETTER.sub(r"\1 \2 \3", text)  # (i)
    list_numbers = None
    listing = None
    if ";" in text:
        found = []
        for part in text.split(";"):
            lead_part = re.match(r"[(#\-]?\s*(" + _HOUSE_NUMBER + r"(?:\s*[-/&]\s*" + _HOUSE_NUMBER + r")*)", part.strip())
            if lead_part:
                found += _HOUSE_NUMBER_RUN.findall(re.sub(r"\s*([-/&])\s*", r"\1", lead_part.group(1)))
        list_numbers = frozenset(n.lstrip("0") or "0" for n in found) or None
        parts = [part.strip() for part in text.split(";")]
        if _first_address_complete(parts[0]):
            # convention 21: the list reads as its first address, and a `; #99` tail is a unit designator
            units = [part for part in parts[1:] if re.fullmatch(r"#\s*[A-Z]?\d+[A-Z]?|#\s*[A-Z]", part)]
            text = ", ".join([parts[0], *units])
        else:
            listing = " ".join(text.split())  # an incomplete first address: the list is compared as written
            text = parts[0]
    glued_number = _GLUED_HOUSE_NUMBER.match(text)
    # Convention 15: a parenthesized designator (`(LOT 11)`) is a designator; other parentheses are dropped.
    text = re.sub(r"\(\s*((?:#|" + _DESIGNATOR_PATTERN + r")\s*[-:.#]?\s*[A-Z]?\d[^)]*)\)", r" \1 ", text)
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[\[\]()]", "", text)  # (c) stray brackets and parentheses drop as periods do
    text = _AMPERSAND_LETTER.sub(lambda m: f"{m.group(1)} # {m.group(2)}" if m.group(1) in _SUFFIX else m.group(0), text)  # (h)
    text = re.sub(r"\s*&\s*", "&", text)  # convention 14: spacing around `&` is normalized
    text = text.replace("#", " # ").replace(".", "").replace("'", "").replace(":", " ")
    segments = [re.sub(r"\s+", " ", s).strip() for s in re.split(r"[,;\n\r]+", text)]  # `;` lists read by the first address
    segments = [s for s in segments if s]
    if not segments:
        return None
    listed = []
    while len(segments) > 1 and re.fullmatch(r"(?:&|AND\s)?\s*\d+[A-Z]?", segments[0]):
        listed.append(re.sub(r"\D", "", segments.pop(0)))
    first = re.sub(r"^(?:&|AND\s)\s*", "", segments[0])
    if glued_number:
        first = _GLUED_HOUSE_NUMBER.sub(r"\1 ", first)
    first = re.sub(r"^(\d+[A-Z]?)\s+AND\s+(?=\d)", r"\1&", first)  # `7390 and 7392 Solstice Place`: a number list
    first = re.sub(r"(?<=\d)\s*([-/&])\s*(?=\d)", r"\1", first)
    first = re.sub(r"^(\d+) (\d/\d)-(\d/\d)\b", r"\1 \2-\1 \3", first)  # `315 1/2-1/4`: 315 1/2 to 315 1/4
    first = re.sub(r"^(\d+)\s*-\s*([A-Z])\b", r"\1 # \2", first)
    lead = re.match(r"(" + _HOUSE_NUMBER + r"(?:[-/&]" + _HOUSE_NUMBER + r")*)\b\s*(.*)", first)
    numbers = None
    interval = None
    if lead:
        house = lead.group(1)
        numbers = frozenset(n.lstrip("0") or "0" for n in [*listed, *_HOUSE_NUMBER_RUN.findall(house)])
        if any(re.fullmatch(r"9{%d,}" % _PLACEHOLDER_NINES, n) or n == "0" for n in numbers):
            return None  # placeholder nines (convention 5) and an all-zero house number (convention 17)
        if re.fullmatch(r"\d+-\d+", house):
            first_number, last_number = map(int, house.split("-"))
            interval = min(first_number, last_number), max(first_number, last_number)
        first = lead.group(2)
    kinds, lead_letters = [], []
    # (b) a single letter right after the house number, glued or spaced, is the unit letter (`150 B Well Water Ln`
    # = `150B Well Water Ln`); N, S, E and W stay directionals, and a letter that is the whole street (`100 A ST`) stays a street
    glued_letter = re.fullmatch(r"(\d+)([A-Z])", lead.group(1)) if lead else None
    if glued_letter and glued_letter.group(2) not in _COMPASS and not interval:
        numbers = frozenset(n.lstrip("0") or "0" for n in [*listed, glued_letter.group(1)])
        lead_letters.append(glued_letter.group(2))
    elif lead and (spaced := first.split()) and re.fullmatch(r"[A-Z]", spaced[0]) and spaced[0] not in _COMPASS and any(
            t not in _SUFFIX and t not in _COMPASS and t not in _DESIGNATORS for t in spaced[1:]):
        lead_letters.append(spaced[0])
        first = " ".join(spaced[1:])
    kinds += ["#"] * len(lead_letters)
    designators, tokens = _pull_designators(first.split(), kinds)
    designators = lead_letters + designators
    postdir = ""
    for segment in segments[1:]:
        values, rest = _pull_designators(segment.split(), kinds)
        designators += values
        if len(rest) == 1 and re.fullmatch(r"[A-Z]", rest[0]):
            if rest[0] in _COMPASS:
                postdir = postdir or _COMPASS[rest[0]]
            else:
                designators.append(rest[0])
                kinds.append("#")
        elif len(rest) == 1 and re.fullmatch(r"\d{1,%d}" % _DESIGNATOR_MAX_DIGITS, rest[0]):
            designators.append(rest[0])  # convention 18: a bare 1-3 digit comma segment is a unit
            kinds.append("#")
    predirs = []
    # directionals before the name: a street named by a direction (`NORTH ST`, `N ST`, `2 North`) keeps it as its
    # name; `W NORTH ST` has directional W; `N EAST RUSTIC ROAD` has directionals N and E (name RUSTIC)
    def _name_follows(rest):
        """A name word (not a direction) stands before the first suffix word of `rest`."""
        stop = next((i for i, t in enumerate(rest) if t in _SUFFIX), len(rest))
        return any(t not in _COMPASS for t in rest[:stop])

    while len(tokens) >= 2 and tokens[0] in _COMPASS and _name_follows(tokens[1:]):
        predirs.append(_COMPASS[tokens[0]])
        tokens = tokens[1:]
    if not predirs and len(tokens) >= 2 and tokens[0] in _COMPASS and not (len(tokens) == 2 and tokens[1] in _SUFFIX):
        predirs.append(_COMPASS[tokens[0]])
        tokens = tokens[1:]
    predir = "".join(predirs)
    # Convention 16: a doubled suffix word reads once; the last suffix word is the suffix, earlier suffix-like
    # words are part of the name.
    collapsed = []
    for token in tokens:
        if not (collapsed and token in _SUFFIX and _SUFFIX.get(collapsed[-1]) == _SUFFIX[token]):
            collapsed.append(token)
    tokens = collapsed
    cut = next((i for i in range(len(tokens) - 1, 0, -1) if tokens[i] in _SUFFIX), None)
    if cut is None and tokens and tokens[0] in _SUFFIX:
        tokens = [_SUFFIX[tokens[0]], *tokens[1:]]  # `Avenue K-10`: the leading suffix word in its standard form
    suffix, after, used_after = "", [], False
    if cut is not None:
        suffix, after = _SUFFIX[tokens[cut]], tokens[cut + 1:]
        tokens = tokens[:cut]
    if (cut is None and len(tokens) >= 3 and tokens[-1] in _COMPASS and not (unit_letters and len(tokens[-1]) == 1)
            and any(t not in _COMPASS for t in tokens[1:-1])):
        # convention 13: the directional after a suffixless street (`223 Rock River N` = `223 N Rock River`)
        after = [tokens[-1]]
        tokens = tokens[:-1]
    if after and after[0] in _COMPASS and not (unit_letters and len(after) == 1 and len(after[0]) == 1):
        postdir, after = _COMPASS[after[0]], after[1:]  # convention 20: a lone letter may be a unit instead
    if after and re.fullmatch(r"[A-Z](?:&[A-Z])*", after[0]):
        designators.append(after[0])
        kinds.append("#")
        used_after = True
    elif (suffix and numbers and after and len(after) == 1 and re.fullmatch(r"\d+[A-Z]", after[0])
            and after[0][:-1].lstrip("0") in numbers):
        designators.append(after[0][-1])  # `5800 TEHAMA AVE 5800A`: the house number with a unit letter
        kinds.append("#")
        used_after = True
    elif (suffix and after and re.fullmatch(r"\d{1,%d}" % _DESIGNATOR_MAX_DIGITS, after[0])
            and (len(after) == 1 or _LOCALITY_TAIL.fullmatch(" ".join(after[1:])))):
        designators.append(after[0])  # conventions 10 and 18: a short bare number after a complete street
        kinds.append("#")
        used_after = True
    # Convention 12: a number with no street, or a place name with no street (`135`, `NORTH RICHMOND`), is a
    # missing address (no digit at all is missing under item 1, in the branch above). A street with a digit but no house number (`5th Street`, `NEEDHAM AVE LOT 7`, a relative-position
    # description) is compared on its normalized text (items 4 and 7; P1 ruling 2026-11-28).
    if numbers is None and _INTERSECTION_CONNECTOR.search(" ".join(segments)):
        # Convention 1 with a numbered street (`Lincoln Street & 3rd Avenue`): a connector between two street names
        # with at least two suffix words is an address (P1); with fewer it is missing
        entered = " ".join(segments)
        if sum(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", entered)) < 2:
            return None
        crossing = " ".join(entered.replace("&", " & ").split())
        intersection = _intersection_streets(crossing)
        if intersection is None:
            crossing = _normalize_location_text(crossing)
        return _Address(None, "", (), "", "", (), crossing, intersection)
    if numbers is None:
        # Convention 12: a street with only a city, state or zip tail (`MISSION ST, HESPERIA, CA 92345`) has no digit
        # once the tail is stripped, so it is missing under identity item 1
        if not re.search(r"\d", re.sub(r"[,\s]+(?:[A-Z]{2}\s+)?\d{5}(?:-\d{4})?$", "", " ".join(segments))):
            return None
        if not any(w in _SUFFIX for w in re.findall(r"[A-Z0-9]+", " ".join(segments))):
            return None
        segments[0] = _normalize_location_text(segments[0])
    elif not tokens:
        return None
    return _Address(numbers, predir, tuple(tokens), suffix, postdir, tuple(designators), " ".join(segments),
                    fused_street=bool(glued_number and len(tokens) == 1 and not suffix), number_interval=interval,
                    link_numbers=list_numbers, designator_kinds=tuple(kinds) if len(kinds) == len(designators) else (),
                    leftover=len(after) > (1 if used_after else 0),
                    dirs=frozenset(predirs) | ({postdir} if postdir else frozenset()),
                    locality_tail=cut is None and len(segments) >= 2 and bool(_STATE_ZIP_TAIL.fullmatch(segments[-1])),
                    listing=listing)


def address_relation(a, b):
    """`m` (a side is blank or has a placeholder number), `ne` (different street address), `eq`, `pre` (same
    number and street, the suffix missing on one side), `umiss` (a unit designator on one side only) or
    `unit_ne` (different designators). Handles USPS suffixes, compass words, city, state and zip tails,
    two-street crossings, and designators (`UNIT n`, `#x`, `LOT`, `BLDG`, `APT`, `STE`, `SP/SPC/SPACE`, `VILLA`, a doubled
    designator word, a bare unit letter) and house-number ranges (`12-16`, `12&14`, `12/14`: equal when
    the ends are equal)."""
    return _compare_addresses(_parse_address(a), _parse_address(b))


def _full_words(address):
    """The street's words with every suffix-like word in its standard form (`CANYON` is `CYN`)."""
    return tuple(_SUFFIX.get(w, w) for w in address.name) + ((address.suffix,) if address.suffix else ())


def _without_trailing_suffix(address):
    words = _full_words(address)
    return words[:-1] if address.suffix else None


def _trim_locality(left, right):
    """Convention 25(a): a comma-form address with a state or zip tail and no suffix word may end its name in the
    city (the other side may carry a suffix word) (`1940 BEALE CI LINCOLN, CA 95648`); when the other side's name is the front of it, the city is the tail."""
    for longer, shorter in ((left, right), (right, left)):
        if (longer.locality_tail and not longer.suffix and len(longer.name) > len(shorter.name)
                and longer.name[:len(shorter.name)] == shorter.name):
            trimmed = replace(longer, name=shorter.name, locality_tail=False)
            return (trimmed, right) if longer is left else (left, trimmed)
    return left, right


def _designator_values(address):
    """Convention 25(e): punctuation inside a designator drops (`LOT E-11` = `LOT E11`)."""
    return tuple(re.sub(r"[^A-Z0-9]", "", d) or d for d in address.designators)


def _joined(words):
    """Convention 25(d): street names compare with internal spaces removed."""
    return "".join(words)


def _designators_unrelated(left, right):
    """rule 3: two different designator sets are `unit_ne` unless either has a numeric range (`\\d-\\d`) or a
    designator equals one on the other side with a house number in front (`A` and `206A` at 206)."""
    values = [*left.designators, *right.designators]
    if any(re.search(r"\d\s*-\s*\d", d) for d in values):
        return False
    for mine, theirs in ((left, right), (right, left)):
        numbers = {n for n in mine.numbers if n.isdigit()}
        if any(n + d == t for d in mine.designators for t in theirs.designators for n in numbers):
            return False
    return True


def _compare_addresses(left, right):
    if left is None or right is None:
        return "m"
    if left.intersection is not None or right.intersection is not None:
        return "eq" if left.intersection == right.intersection else "ne"
    if left.numbers is None or right.numbers is None:
        return "eq" if left.numbers is right.numbers is None and left.text == right.text else "ne"
    if left.numbers != right.numbers:
        return "ne"
    if left.listing or right.listing:
        return "eq" if left.listing == right.listing else "ne"  # convention 21: an incomplete list as written
    left, right = _trim_locality(left, right)
    # Convention 13: a directional is part of the street name, equal before or after it; different
    # directionals are different streets; a directional on one side only reads `pre`.
    left_direction, right_direction = left.direction, right.direction
    same_street = (
        _joined(left.name) == _joined(right.name)
        and (not (left_direction and right_direction) or left_direction == right_direction)
        and (not (left.suffix and right.suffix) or left.suffix == right.suffix)
    )
    # Convention 16 (refined): one street's words equal the other's minus a trailing suffix word (`Old Topanga Canyon`
    # and `Old Topanga Canyon Rd`; `620 SILVER SPUR` and `620 SILVER SPUR WAY`): the suffix is missing on one side
    trailing_suffix = (not same_street and not left.leftover and not right.leftover and (not (left_direction and right_direction) or left_direction == right_direction)
                       and (_joined(_without_trailing_suffix(right) or ()) == _joined(_full_words(left)) and _without_trailing_suffix(right) is not None
                            or _joined(_without_trailing_suffix(left) or ()) == _joined(_full_words(right)) and _without_trailing_suffix(left) is not None))
    if (not same_street and not trailing_suffix
            and not (left.matches_fused_street(right) or right.matches_fused_street(left))):
        return "ne"
    left_designators, right_designators = _designator_values(left), _designator_values(right)
    if left_designators != right_designators:
        if not left.designators or not right.designators:
            return "umiss"
        if not _designators_unrelated(left, right):
            # rule 3: a range, or a designator that is the other with the house number in front, reads as if
            # neither record carried a designator
            return "pre" if (same_street or trailing_suffix) and (bool(left.suffix) != bool(right.suffix)
                                                                  or bool(left_direction) != bool(right_direction)
                                                                  or trailing_suffix) else "eq"
        return "unit_ne"
    if left.designator_kinds and right.designator_kinds and any(
            x[1] != y[1] and "#" not in (x[1], y[1])
            for x, y in zip(sorted(zip(left_designators, left.designator_kinds)),
                            sorted(zip(right_designators, right.designator_kinds)))):
        return "unit_ne"  # the same identifier on different kinds of unit (`BLDG D` and `UNIT D`)
    tail_missing = bool(left.suffix) != bool(right.suffix) or bool(left_direction) != bool(right_direction)
    return "pre" if (same_street or trailing_suffix) and (tail_missing or trailing_suffix) else "eq"


# rule 3: a NOTES cell that is only a unit or building designator (`B101`, `Unit A`, `Unit 215`, `#5`, `BLDG 8`;
# `Unit N of M` reads as `Unit N`).
_NOTES_DESIGNATOR = re.compile(
    r"(?:(?:" + _DESIGNATOR_PATTERN + r"|#)\s*[-:.#]?\s*(\d{1,4}[A-Z]?|[A-Z]\d{0,4})"
    r"|([A-Z]\d{1,3}))(?:\s+OF\s+\d+)?")


def _notes_designator(notes):
    match = _NOTES_DESIGNATOR.fullmatch(_text_stripped(notes).upper().rstrip(".").strip())
    return (match.group(1) or match.group(2)) if match else None


def _effective_addresses(left, right, notes_a, notes_b):
    """The parsed addresses of two records with rule 3 applied: a record whose NOTES is a designator and whose
    address carries none takes it as its address designator, when the other record carries a designator.
    `left` and `right` are the records' `_record_address(record, ctx)[0]`, `notes_a` and `notes_b` their
    `_notes_designator(NOTES)` (RecordFeatures `record_address` and `notes_designator`)."""
    if left is None or right is None or left.numbers is None or right.numbers is None:
        return left, right
    other_has = (bool(right.designators) or notes_b is not None, bool(left.designators) or notes_a is not None)
    if notes_a and not left.designators and other_has[0]:
        left = replace(left, designators=(notes_a,), designator_kinds=("#",))
    if notes_b and not right.designators and other_has[1]:
        right = replace(right, designators=(notes_b,), designator_kinds=("#",))
    return left, right


def _suffix_only_differs(a, b):
    """Convention 16: same house number, street name and designators, both suffixes present and different."""
    left, right = _parse_address(a), _parse_address(b)
    if (left is None or right is None or left.numbers is None or right.numbers is None
            or left.intersection is not None or right.intersection is not None):
        return False
    return (left.numbers == right.numbers and left.name == right.name and left.designators == right.designators
            and not (left.direction and right.direction and left.direction != right.direction)
            and bool(left.suffix) and bool(right.suffix) and left.suffix != right.suffix)


# ---------------------------------------------------------------------------
# The context
# ---------------------------------------------------------------------------

_RECORD_SIDE_COLUMNS = ("YEAR", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID", "PROJECT_NAME", "UNIT_CAT",
                        "TENURE", "NOTES")


class Context:
    """What a pair cannot know: the project-number keys of each (jurisdiction, filing year), the inner codes
    that are record-type labels of a jurisdiction (rule 3), and the permit ids of each filing and address (rule 3).
    Built by `build_context`."""

    def __init__(self, project_numbers=None, drop_codes=None, unit_letter_streets=None,
                 filing_ids=None, address_ids=None):
        self.unit_letter_streets = frozenset(unit_letter_streets or ())
        # (jurisdiction, house numbers, street name) -> permit key texts filed at that address in any filing (rule 3 guard)
        self.address_ids = dict(address_ids or {})
        self.filing_ids = dict(filing_ids or {})  # (jurisdiction, county, filing year) -> permit key texts (rule 3)
        # the same, inverted: permit key text -> the filings that hold it, so "some filing holds both ids" is a set
        # intersection instead of a scan of every filing in the state
        self.filings_of_id = defaultdict(set)
        for filing, ids in self.filing_ids.items():
            for key_text in ids:
                self.filings_of_id[key_text].add(filing)
        self.drop_codes = {k: frozenset(v) for k, v in (drop_codes or {}).items()}
        self.project_numbers = {
            k: _KeySet(v, self.drop_codes.get(k[0], frozenset())) for k, v in (project_numbers or {}).items()}
        self._empty = {}

    def projects_of(self, record):
        scope = (_norm_str(record.get("JURIS_NAME")), _norm_key("YEAR", record.get("YEAR")))
        found = self.project_numbers.get(scope)
        if found is not None:
            return found
        codes = self.drop_codes.get(scope[0], frozenset())
        if codes not in self._empty:
            self._empty[codes] = _KeySet((), codes)
        return self._empty[codes]


def _different_addresses(addresses, parcels=None):
    """True when two of the addresses are different street addresses (relation `ne`). Two addresses that differ
    only in the suffix and whose records share a parcel are one address with a suffix entry error
    (convention 16), so they do not count."""
    pairs = list(dict.fromkeys(zip(addresses, parcels))) if parcels is not None else \
        [(a, frozenset()) for a in dict.fromkeys(addresses)]
    for i in range(len(pairs)):
        for j in range(i + 1, len(pairs)):
            if address_relation(pairs[i][0], pairs[j][0]) == "ne":
                if (pairs[i][1] & pairs[j][1]) and _suffix_only_differs(pairs[i][0], pairs[j][0]):
                    continue
                return True
    return False


def _parcel_digits(record):
    return frozenset(_apn_digits(_text_stripped(v).upper()) for v in (record.get("APN"), record.get("PRIOR_APN"))
                     if parcel_state(v) == "ok")


def _record_type_codes(tracking, juris, texts):
    """rule 3 census exception: inner codes of one jurisdiction whose ids differ only in the code and share an
    address (Fresno `-SDBP-` / `-MSFN-`, one house at two stages) are record-type labels and drop. Per record, in
    record order: `tracking` its JURS_TRACKING_ID, `juris` its `_norm_str(JURIS_NAME)`, `texts` its `_record_text`."""
    groups = {}
    for k in range(len(texts)):
        text = _text_stripped(tracking[k]).upper()
        if not re.search(r"\d-[A-Z]+-\d", text):
            continue
        for token in _split_tokens(text):
            codes = [m.group() for m in _LETTERS_ONLY_WORD.finditer(token) if _inner_code(token, m)]
            forms = _token_forms(token, _ALL_CODES) if len(codes) == 1 else None
            if forms is not None:
                groups.setdefault((juris[k], forms[1]), {}).setdefault(codes[0], []).append(texts[k])
    dropped = {}
    for (juris, _), by_code in groups.items():
        names = list(by_code)
        if any(address_relation(a, b) == "eq" for i, x in enumerate(names) for y in names[i + 1:]
               for a in by_code[x] for b in by_code[y]):
            dropped.setdefault(juris, set()).update(names)
    return dropped


def _street_key(record, address):
    return (_norm_str(record.get("JURIS_NAME")), address.numbers, address.name, address.suffix)


def _unit_letter_streets(texts, addresses, juris_names):
    """Convention 20: (jurisdiction, house numbers, street) of the records that carry a single-letter unit
    designator; a lone N, S, E or W after the suffix at such an address is a unit letter, not a directional.
    Per record: `texts` its `_record_text`, `addresses` its `_parse_address(record_text)`, `juris_names` its
    JURIS_NAME as entered."""
    streets = set()
    for text, address, juris in zip(texts, addresses, juris_names):
        if not text:
            continue
        if (address is not None and address.numbers is not None
                and any(len(d) == 1 and d.isalpha() for d in address.designators)):
            streets.add(_street_key({"JURIS_NAME": juris}, address))
    return streets


def _record_text(record):
    """The street text of a record with conventions 22 and 23 applied: on a mobile-home record a trailing 1 to 3
    digit number is the space designator; a missing address with a house number and a suffixed street in
    PROJECT_NAME takes that text as the address."""
    street = _text_stripped(record.get("STREET_ADDRESS"))
    parsed = _parse_address(street) if street else None
    if parsed is None:
        name = _text_stripped(record.get("PROJECT_NAME"))
        named = _parse_address(name) if name else None
        return name if named is not None and named.numbers is not None and named.suffix else street
    if _norm_str(record.get("UNIT_CAT")) == "MH" and parsed.numbers is not None and not parsed.designators:
        # the street part (before the first comma) ends in the space number: `19734 Avenue 18, Madera` has space 18
        head, comma, tail = street.strip().partition(",")
        match = re.fullmatch(r"(.*[A-Za-z]\S*|.*\D)\s+(\d{1,%d})" % _DESIGNATOR_MAX_DIGITS, head.strip())
        # a number right after HIGHWAY, HWY, ROUTE, RTE, SR or I- is the route, part of the street name
        if match and not re.search(r"(?:^|[\s,])(?:HIGHWAY|HWY|ROUTE|RTE|SR|I-|CR|COUNTY ROAD)$", match.group(1).upper()):
            return f"{match.group(1)} #{match.group(2)}{comma}{tail}"
    return street


def _record_address(record, ctx):
    """The parsed address of a record with convention 20 applied (a lone direction letter that is a unit)."""
    text = _record_text(record)
    address = _parse_address(text)
    if (ctx is not None and ctx.unit_letter_streets and address is not None and address.postdir
            and re.search(r"[\s,]([NSEW])\W*$", text.upper())):
        letters = _parse_address(text, unit_letters=True)
        if letters is not None and _street_key(record, letters) in ctx.unit_letter_streets:
            return letters, True
    return address, False


class _FrameRecords:
    """A frame's records as build_row_identity holds them: {column: array}, the row count, and their RecordFeatures.
    Not a list or tuple, so neither build_context nor the oracle reads it as a record sequence."""
    __slots__ = ("columns", "size", "features")

    def __init__(self, columns, size, features):
        self.columns, self.size, self.features = columns, size, features


def build_context(records):
    """The `Context` of `records` (an iterable of record mappings, a DataFrame, or a `_FrameRecords` from
    build_row_identity): a permit token is a
    project number when it appears on two or more different street addresses (relation `ne`) in one filing
    of a jurisdiction (rule 3), and then it is a project number in every filing of that jurisdiction
    (convention, 2026-11-26). Tokens spelled differently but equal under item 2 (either form) are one token."""
    if isinstance(records, _FrameRecords):
        columns, size, features = records.columns, records.size, records.features
    else:
        if isinstance(records, pd.DataFrame):
            records = records.to_dict("records")
        elif not isinstance(records, (list, tuple)):
            records = list(records)
        columns, size = _columns_of(records), len(records)
        features = record_features(columns, size)
    missing = np.full(size, None, dtype=object)
    filing, texts = features.filing, features.record_text
    juris = [f[0] for f in filing]  # _norm_str(JURIS_NAME), by _filing's definition
    drop_codes = _record_type_codes(columns.get("JURS_TRACKING_ID", missing), juris, texts)
    # rule 3: a permit id read from PROJECT_NAME is tested for project-number status like a tracking-id token.
    tracking_keys = _declared(columns, size, ("JURS_TRACKING_ID", "JURIS_NAME"), lambda record: permit_key(
        record.get("JURS_TRACKING_ID"), _KeySet((), frozenset(drop_codes.get(_norm_str(record.get("JURIS_NAME")), ())))))
    name_keys = _per_distinct_value((columns.get("PROJECT_NAME", missing), texts),
                                    lambda name, text: _project_name_key(name, (), text))
    address_keys = _declared(columns, size, ("STREET_ADDRESS", "JURIS_NAME"), _address_key)
    parcels = _declared(columns, size, ("APN", "PRIOR_APN"), _parcel_digits)
    filing_ids = defaultdict(set)
    address_ids = defaultdict(set)
    seen = {}
    scopes = set()
    for k in range(size):  # record order: first-wins `seen`, then `by_form`
        scope = (filing[k][0], filing[k][2])  # (_norm_str(JURIS_NAME), _norm_key("YEAR", YEAR)), by _filing's definition
        scopes.add(scope)
        ids = [_key_text(key) for key in tracking_keys[k]]
        filing_ids[filing[k]].update(ids)
        if address_keys[k] is not None:
            address_ids[address_keys[k]].update(ids)
        for key in (*tracking_keys[k], *name_keys[k]):
            seen.setdefault(scope, []).append((key, texts[k], parcels[k]))
    project_keys = {}
    for scope, entries in seen.items():
        # union tokens that share a compact or a numeric form
        sets = _UnionFind()

        by_form = {}  # form -> {prefix: first entry}
        for i, (key, _, _) in enumerate(entries):
            for form in (("c", key[0]), ("n", key[1])):
                prefixes = by_form.setdefault(form, {})
                # rule 3 (S4 task 3): a project number is one id on several addresses, and across different addresses a
                # letters-only prefix difference is a different series, so only identical prefixes join
                if _key_prefix(key) in prefixes:
                    sets.union(i, prefixes[_key_prefix(key)])
                else:
                    prefixes[_key_prefix(key)] = i
        clusters = {}
        for i, (key, address, parcels) in enumerate(entries):
            members = clusters.setdefault(sets.find(i), ([], [], []))
            members[0].append(key)
            members[1].append(address)
            members[2].append(parcels)
        for keys, addresses, parcels in clusters.values():
            if _different_addresses(addresses, parcels):
                project_keys.setdefault(scope[0], set()).update(keys)
    projects = {scope: project_keys[scope[0]] for scope in scopes if scope[0] in project_keys}
    return Context(projects, drop_codes,
                   _unit_letter_streets(texts, features.address, columns.get("JURIS_NAME", missing)),
                   filing_ids, address_ids)


# ---------------------------------------------------------------------------
# The pair verdict
# ---------------------------------------------------------------------------

_LINKING_ADDRESS = frozenset({"eq", "pre", "umiss", "unit_ne"})


@dataclass(frozen=True)
class Relation:
    verdict: str          # SAME, NEAR, TWO_UNITS or UNRELATED
    evidence: tuple       # sorted from permit_differs, intersection_parcels_differ, both_in_filing
    components: dict      # permit, parcel, address, category, tenure relation codes
    kinds: frozenset      # differing kinds among category, tenure, permit, parcel, unit_suffix
    suffix_entry: bool = False  # convention 16: a suffix difference read as `pre` (parcel and permit equal)
    entry_rule: str = ""  # rule 3: `planning_vs_building` or `same_permit_twice` (one house entered twice)
    designator_equal: bool = False  # both records carry the same unit designator (rule 3 applied)
    permit_one_char: bool = False  # rule 3: the permit ids differ by one character and the pair reads as one home


def _filing(record):
    return (_norm_str(record.get("JURIS_NAME")), _norm_str(record.get("CNTY_NAME")), _norm_key("YEAR", record.get("YEAR")))


# ---------------------------------------------------------------------------
# rule 3: one house entered twice
# ---------------------------------------------------------------------------

_PLANNING_KEYS = None
_ATTACHED_CATEGORIES = frozenset({"SFA", "2 TO 4", "5+"})
_PARCEL_SHAPED = re.compile(r"\d{3,4}(?:-\d{3,4}){2,3}")  # groups of 3 to 4 digits; a bare digit run is not


def _planning_keys():
    """{(jurisdiction, prefix key)} of the planning and zoning case formats: the `prefix` edge cases of class PLANNING. A key
    no case lists is building."""
    global _PLANNING_KEYS
    if _PLANNING_KEYS is None:
        _PLANNING_KEYS = frozenset((c["jurisdiction"], c["prefix"]) for c in load_edge_cases(EDGE_CASES_PATH)
                                   if c.get("category") == PREFIX and c["class"] == "PLANNING")
    return _PLANNING_KEYS


def _prefix_key(token):
    """The letters before the first digit of an id token, or `#` plus its digit shape when it starts with a digit."""
    token = re.sub(r"^[^A-Z0-9]+", "", token.upper())
    match = re.match(r"[A-Z]+", token)
    if match:
        return match.group(0)
    return "#" + re.sub(r"[A-Z]+", "A", re.sub(r"\d+", lambda m: "9" * min(len(m.group()), 9), token))


def _entry_tokens(record, ctx):
    """(token, forms) of the record's permit ids for rule 3: project numbers, ids that are the record's own street
    address (text starting with its house number) and parcel-shaped ids are not permit ids."""
    text = _text_stripped(record.get("JURS_TRACKING_ID")).upper()
    if not text:
        return []
    projects = ctx.projects_of(record)
    house = re.match(r"\d+", _record_text(record))
    tokens = []
    for token in _split_tokens(text):
        token = token.strip()
        if (house and re.match(re.escape(house.group()) + r"\b", token)) or _PARCEL_SHAPED.fullmatch(token):
            continue
        forms = _token_forms(token, projects.drop_codes)
        if forms is not None and forms not in projects and all(forms != f for _, f in tokens):
            tokens.append((token, forms))
    return tokens


def _stage_cell(record, stage):
    """(date, count) of one stage of a record: the date as stripped text, the count as an int (0 when missing
    or not a number)."""
    _, date_col, count_col = STAGES[stage]
    return _text_stripped(record.get(date_col)), safe_int(record.get(count_col)) or 0


def _stage_cells(record):
    """The `_stage_cell` of every stage of a record, in STAGES order (what the stage predicates read)."""
    return tuple(_stage_cell(record, stage) for stage in STAGES)


class _DeclaredInputs(dict):
    """The columns a feature's scalar function declares it reads. Reading any other column raises KeyError: the
    declared columns are the key `_per_distinct_value` deduplicates on, so an undeclared read would be wrong for
    some rows."""

    def get(self, name, default=None):
        return self[name]


class RecordFeatures(NamedTuple):
    """Per-record facts `relate` reads (design D1), each from its scalar function. As built by `record_features`,
    each field is an array over the frame's rows; `stage_cells` is one array per stage, in STAGES order. `at(k)` gives
    the same fields at row k."""
    record_text: object        # feature 06 _record_text
    address: object            # feature 07 _parse_address(record_text)
    notes_designator: object   # feature 14 _notes_designator
    filing: object             # feature 04 _filing  (filing[0] is _norm_str(JURIS_NAME) by _filing's definition)
    unit_cat: object           # feature 13 _norm_str(UNIT_CAT)
    tenure: object             # feature 13 _norm_str(TENURE)
    misspelled_suffix: object  # feature 19 _MISSPELLED_SUFFIX.search(record_text.upper()) is not None
    stage_cells: tuple         # feature 05 _stage_cell(record, stage), one array per stage
    # built by context_features, after build_context (None until then)
    record_address: object = None  # feature 08 _record_address(record, ctx)[0]
    unit_letter: object = None     # feature 08 _record_address(record, ctx)[1]
    permit_keys: object = None     # feature 10 permit_key(JURS_TRACKING_ID, ctx.projects_of(record))
    name_keys: object = None       # feature 11 _project_name_key(PROJECT_NAME, ctx.projects_of(record), record_text)

    def at(self, k):
        """The fields at row k; `stage_cells` as the per-stage tuple, and None for a field that was not built."""
        return RecordFeatures._make(
            tuple(column[k] for column in self.stage_cells) if name == "stage_cells"
            else None if column is None else column[k]
            for name, column in zip(self._fields, self))


_RECORD_TEXT_INPUTS = ("STREET_ADDRESS", "PROJECT_NAME", "UNIT_CAT")
_FILING_INPUTS = ("JURIS_NAME", "CNTY_NAME", "YEAR")
_FEATURE_COLUMNS = tuple(dict.fromkeys((*_RECORD_TEXT_INPUTS, *_FILING_INPUTS, "NOTES", "TENURE",
                                        *(c for _, date, count in STAGES.values() for c in (date, count)))))
# what build_context reads besides the RecordFeatures inputs; the context features declare no further column
_CONTEXT_COLUMNS = tuple(dict.fromkeys((*_FEATURE_COLUMNS, "JURS_TRACKING_ID", "APN", "PRIOR_APN")))


def _columns_of(records):
    """{column name: object array of record.get(name)} of a sequence of record mappings, over the columns
    build_context and the RecordFeatures read. Assigned element by element: no dtype inference (2023 stays int,
    "" stays "")."""
    columns = {}
    for name in _CONTEXT_COLUMNS:
        column = np.empty(len(records), dtype=object)
        for k, record in enumerate(records):
            column[k] = record.get(name)
        columns[name] = column
    return columns


def _declared(columns, size, names, function):
    """`function(record)` of every row, once per distinct input (`_per_distinct_value`), where `record` holds only
    the declared columns `names` (`_DeclaredInputs`). A column absent from `columns` reads as missing."""
    missing = np.full(size, None, dtype=object)
    return _per_distinct_value(tuple(columns.get(n, missing) for n in names),
                               lambda *cells: function(_DeclaredInputs(zip(names, cells))))


def record_features(columns, size):
    """The RecordFeatures of `size` records given as {column name: array}. A column absent from `columns` reads as
    missing in every record, as `record.get` does. Each feature calls its scalar function once per distinct input
    (`_per_distinct_value`, so values `pd.factorize` puts in one class must give one result), on a mapping of only the
    columns it declares (`_DeclaredInputs`). The stage dates are whatever `columns` holds: build_row_identity passes
    `compared`, which holds the rule 2 interpreted dates."""
    missing = np.full(size, None, dtype=object)
    record_text = _declared(columns, size, _RECORD_TEXT_INPUTS, lambda record: _record_text(record))
    stage_cells = tuple(_declared(columns, size, (date, count), lambda record, stage=stage: _stage_cell(record, stage))
                        for stage, (_, date, count) in STAGES.items())
    return RecordFeatures(
        record_text,
        _per_distinct_value(record_text, lambda text: _parse_address(text)),
        _per_distinct_value(columns.get("NOTES", missing), lambda notes: _notes_designator(notes)),
        _declared(columns, size, _FILING_INPUTS, lambda record: _filing(record)),
        _per_distinct_value(columns.get("UNIT_CAT", missing), lambda value: _norm_str(value)),
        _per_distinct_value(columns.get("TENURE", missing), lambda value: _norm_str(value)),
        _per_distinct_value(record_text, lambda text: _MISSPELLED_SUFFIX.search(text.upper()) is not None),
        stage_cells)


def context_features(features, columns, size, ctx):
    """`features` (from `record_features(columns, size)`) with the fields that read the context `ctx` added:
    `record_address` and `unit_letter` (feature 08), `permit_keys` (feature 10) and `name_keys` (feature 11), each once per
    distinct input on its declared columns. `permit_key`, `_project_name_key` and `_record_address` are looked up
    by global name at call time (tests patch `permit_key`)."""
    missing = np.full(size, None, dtype=object)
    addressed = _declared(columns, size, ("STREET_ADDRESS", "PROJECT_NAME", "UNIT_CAT", "JURIS_NAME"),
                          lambda record: _record_address(record, ctx))
    record_address, unit_letter = np.empty(size, dtype=object), np.empty(size, dtype=object)
    for k, (address, letter) in enumerate(addressed):
        record_address[k], unit_letter[k] = address, letter
    permit_keys = _declared(columns, size, ("JURS_TRACKING_ID", "JURIS_NAME", "YEAR"),
                            lambda record: permit_key(record.get("JURS_TRACKING_ID"), ctx.projects_of(record)))
    scope_names = ("PROJECT_NAME", "JURIS_NAME", "YEAR")

    def name_key(*cells):  # the declared columns, then the record_text feature
        record = _DeclaredInputs(zip(scope_names, cells))
        return _project_name_key(record.get("PROJECT_NAME"), ctx.projects_of(record), cells[-1])

    name_keys = _per_distinct_value((*(columns.get(n, missing) for n in scope_names), features.record_text), name_key)
    return features._replace(record_address=record_address, unit_letter=unit_letter, permit_keys=permit_keys,
                             name_keys=name_keys)


_COMPLETION = tuple(STAGES).index("completion")


def _shared_completion(cells_a, cells_b):
    """One structure completes once: the same completion date with a count of 1 on both records. `cells_a` and
    `cells_b` are the records' `_stage_cells`."""
    (date_a, count_a), (date_b, count_b) = cells_a[_COMPLETION], cells_b[_COMPLETION]
    return bool(date_a and date_a == date_b and count_a == 1 == count_b)


def stage_limit_applies(cells_a, cells_b):
    """rule 3: the limit that a stage held by both records with different dates or counts leaves the pair to rule 7 does not apply when the records share a completion event. `cells_a` and `cells_b` are `_stage_cells`."""
    return _stage_values_differ(cells_a, cells_b) and not _shared_completion(cells_a, cells_b)


def _shared_stage_event(cells_a, cells_b):
    """The same stage with the same date and a count of 1 on both records (`_stage_cells`)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_a == date_b and count_a == 1 == count_b:
            return True
    return False


def _stage_values_differ(cells_a, cells_b):
    """Any stage held by both records with different dates or counts (a stage on one record only is fine)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and count_a > 0 and count_b > 0 and (date_a != date_b or count_a != count_b):
            return True
    return False


def _stage_dates_differ(cells_a, cells_b):
    """rule 3: both records hold one stage (a date and a count above 0) with different dates."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and date_a != date_b and count_a > 0 and count_b > 0:
            return True
    return False


def _shares_stage(cells_a, cells_b):
    """rule 3: both records hold one stage (a date and a count above 0)."""
    for (date_a, count_a), (date_b, count_b) in zip(cells_a, cells_b):
        if date_a and date_b and count_a > 0 and count_b > 0:
            return True
    return False


def _filing_holds_differing_ids(keys_a, keys_b, ctx):
    """rule 3 across filings, the guard rule 3 has: some filing holds an id only `keys_a` has and an id only `keys_b` has."""
    own, other = _KeySet(keys_a), _KeySet(keys_b)
    only_a = [_key_text(k) for k in keys_a if k not in other]
    only_b = [_key_text(k) for k in keys_b if k not in own]
    return _some_filing_holds_both(only_a, only_b, ctx)


def _some_filing_holds_both(texts_a, texts_b, ctx):
    """Some filing holds an id of `texts_a` and an id of `texts_b` (key texts)."""
    index = ctx.filings_of_id
    filings_b = set()
    for y in texts_b:
        filings_b |= index.get(y, set())
    return bool(filings_b) and any(not filings_b.isdisjoint(index.get(x, ())) for x in texts_a)


def _address_key(record):
    """(jurisdiction, house numbers, street name) of a record's street address with a house number, else None."""
    address = _parse_address(_text_stripped(record.get("STREET_ADDRESS")).upper())
    if address is None or not address.numbers:
        return None
    return _norm_str(record.get("JURIS_NAME")), address.numbers, address.name


def _permit_one_char_apart(keys_a, keys_b, ctx, a, b):
    """rule 3: some id of one record is one inserted, deleted or substituted character from an id of the other, no
    filing holds both of those ids, and no filing holds at that address a third id one character from either (a run of
    consecutive permits is separate buildings: Indian Wells 46235 Amethyst Dr `-604`, `-605`, `-606`)."""
    address = _address_key(a)
    at_address = ctx.address_ids.get(address, ()) if address is not None else ()
    own, other = _KeySet(keys_a), _KeySet(keys_b)
    for x in keys_a:
        if x in other:
            continue
        for y in keys_b:
            if y in own or not _one_character_apart(_key_text(x), _key_text(y)):
                continue
            if _some_filing_holds_both((_key_text(x),), (_key_text(y),), ctx):
                continue
            pair = (_key_text(x), _key_text(y))
            if any(z not in pair and any(_one_character_apart(z, p) for p in pair) for z in at_address):
                continue
            return True
    return False


def _notes_differ(a, b):
    """Both NOTES non-blank and different after trim and case (an edge case decides those)."""
    first, second = (" ".join(_text_stripped(r.get("NOTES")).casefold().split()) for r in (a, b))
    return bool(first and second and first != second)


def _scope_tags(record):
    text = " ".join(_text_stripped(record.get(c)) for c in ("NOTES", "PROJECT_NAME")).upper()
    return {"jadu": bool(re.search(r"\bJADU\b", text)), "adu": bool(re.search(r"\bADU\b", text)),
            "addition": bool(re.search(r"\bADDITION\b", text)),
            "sf": frozenset(re.sub(r"\D", "", n) for n in re.findall(
                r"(\d[\d,]*)\s*(?:SF\b|SQ\.? ?FT|SQFT|SQUARE F)", text))}


def _scopes_differ(a, b):
    """NOTES or PROJECT_NAME name different scopes: a JADU against an ADU, different square footage, an addition
    against new construction."""
    left, right = _scope_tags(a), _scope_tags(b)
    jadu_only = lambda tags: tags["jadu"] and not tags["adu"]
    adu_only = lambda tags: tags["adu"] and not tags["jadu"]
    return ((jadu_only(left) and adu_only(right)) or (jadu_only(right) and adu_only(left))
            or (left["sf"] and right["sf"] and left["sf"] != right["sf"])
            or left["addition"] != right["addition"])


def _entry_rule(fa, fb, a, b, ctx, address, parcel):
    """rule 3: `planning_vs_building` (a), `same_permit_twice` (b) or ''. Both need address `eq` with a house
    number, the same UNIT_CAT, a shared stage event and (through `eq`) no differing designators. `fa` and `fb`
    are the records' RecordFeatures rows."""
    if address != "eq" or fa.unit_cat != fb.unit_cat:
        return ""
    left, right = _effective_addresses(fa.record_address, fb.record_address, fa.notes_designator, fb.notes_designator)
    if (left is None or right is None or left.numbers is None or right.numbers is None
            or left.intersection is not None or right.intersection is not None
            or not _shared_stage_event(fa.stage_cells, fb.stage_cells)):
        return ""
    tokens_a, tokens_b = _entry_tokens(a, ctx), _entry_tokens(b, ctx)
    if not tokens_a or not tokens_b:
        return ""
    relation = permit_relation(tuple(f for _, f in tokens_a), tuple(f for _, f in tokens_b))
    juris = fa.filing[0]
    planning = _planning_keys()
    sides = [{(juris, _prefix_key(t)) in planning for t, _ in tokens} for tokens in (tokens_a, tokens_b)]
    if (relation == "differs" and sorted(map(tuple, map(sorted, sides))) == [(False,), (True,)]
            and not stage_limit_applies(fa.stage_cells, fb.stage_cells)):  # rule 7 decide a stage that holds different dates or counts
        return "planning_vs_building"
    keys_a, keys_b = (_KeySet(f for _, f in tokens) for tokens in (tokens_a, tokens_b))
    equal_sets = (all(f in keys_b for _, f in tokens_a) and all(f in keys_a for _, f in tokens_b))
    if (relation == "equal" and equal_sets and fa.filing == fb.filing and not _scopes_differ(a, b)
            and not stage_limit_applies(fa.stage_cells, fb.stage_cells) and not _notes_differ(a, b)
            and not (fa.unit_cat in _ATTACHED_CATEGORIES and parcel == "differs")):
        return "same_permit_twice"
    return ""


def relate(a, b, ctx, *, features=None):
    """The verdict on whether records `a` and `b` (mappings with the record-view columns) are one unit.

    A pair is linked only by a shared permit number or agreeing street addresses (`eq`, `pre`, `umiss`,
    `unit_ne`); different street addresses (`ne`) are different units, whatever the permit or parcel say. `SAME`:
    linked and nothing differs. `NEAR`: linked and differing only in category, tenure, permit, parcel or unit
    suffix; it becomes `TWO_UNITS` on evidence: both tracking ids hold permit keys and the keys are disjoint
    (`permit_differs`), both records in one filing (`both_in_filing`), or two intersection addresses with different
    parcels (`intersection_parcels_differ`).
    `features`: the two records' RecordFeatures rows (`RecordFeatures.at`), when the caller holds the frame's table
    (build_row_identity), with the `context_features` of `ctx`. Without it they are built from `a` and `b` by
    `record_features` and `context_features`, so a call on two plain mappings reads the same scalar functions."""
    if features is None:
        columns = _columns_of((a, b))
        table = context_features(record_features(columns, 2), columns, 2, ctx)
        features = (table.at(0), table.at(1))
    fa, fb = features
    text_a, text_b = fa.record_text, fb.record_text  # conventions 22 and 23: every rule reads the same address
    keys_a, keys_b = fa.permit_keys, fb.permit_keys
    if (fa.notes_designator is None and fb.notes_designator is None
            and not (ctx.unit_letter_streets and (fa.unit_letter or fb.unit_letter))):
        address = address_relation(text_a, text_b)
    else:
        address = _compare_addresses(*_effective_addresses(fa.record_address, fb.record_address,
                                                           fa.notes_designator, fb.notes_designator))
    parcel = parcel_relation(a.get("APN"), a.get("PRIOR_APN"), b.get("APN"), b.get("PRIOR_APN"))
    # rule 3: a letters-only prefix difference is formatting only at one street address with a house number and one
    # valid APN; anywhere else it is a different permit
    left_address, right_address = fa.address, fb.address
    # the address is `eq`, or `pre` when only a suffix or a locality tail is missing on one side (not a one-sided direction)
    same_address = (left_address is not None and right_address is not None and left_address.numbers is not None
                    and right_address.numbers is not None
                    and (address == "eq" or (address == "pre" and bool(left_address.direction) == bool(right_address.direction))))
    prefix_rule = "any" if same_address and parcel == "equal" else "identical"
    # rule 3: overlapping id sets are two projects within one filing; across filings only when both hold one stage
    # with different dates
    # or when any filing holds the ids that differ as separate records (the jurisdiction entered them as two)
    overlap_differs = (fa.filing == fb.filing or _stage_dates_differ(fa.stage_cells, fb.stage_cells)
                       or _filing_holds_differing_ids(keys_a, keys_b, ctx))
    permit = permit_relation(keys_a, keys_b, prefix_rule, overlap_differs)
    tracking_differs = permit == "differs"
    permit_one_char = False
    if (tracking_differs and fa.filing != fb.filing and address == "eq"
            and fa.unit_cat == fb.unit_cat and _shares_stage(fa.stage_cells, fb.stage_cells)
            and not _stage_values_differ(fa.stage_cells, fb.stage_cells)
            and _permit_one_char_apart(keys_a, keys_b, ctx, a, b)):
        permit, tracking_differs, permit_one_char = "equal", False, True  # rule 3
    if permit == "missing":
        # A PROJECT_NAME permit id is equality evidence only (openspec identity items 2 and 7): it can make
        # the permit `equal`, never `differs`.
        with_names = permit_relation(keys_a + fa.name_keys, keys_b + fb.name_keys, prefix_rule)
        permit = "equal" if with_names == "equal" else "missing"
    suffix_entry = (address == "ne" and permit == "equal" and parcel == "equal"
                    and _suffix_only_differs(text_a, text_b))
    if suffix_entry:
        address = "pre"
    # convention 16: the explicit misspelling `CICLE` read as `CIRCLE` is a suffix entry error on one side only
    suffix_entry = suffix_entry or (address in ("eq", "pre") and (not fa.misspelled_suffix) != (not fb.misspelled_suffix))
    components = {
        "permit": permit,
        "parcel": parcel,
        "address": address,
        "category": "equal" if fa.unit_cat == fb.unit_cat else "differs",
        "tenure": "equal" if fa.tenure == fb.tenure else "differs",
    }
    kinds = frozenset(
        [k for k in ("category", "tenure", "permit", "parcel") if components[k] == "differs"]
        + (["unit_suffix"] if address in ("umiss", "unit_ne") else []))
    entry_rule = _entry_rule(fa, fb, a, b, ctx, address, parcel)
    designator_equal = False
    if address in ("eq", "pre", "umiss", "unit_ne"):
        left, right = _effective_addresses(fa.record_address, fb.record_address, fa.notes_designator,
                                           fb.notes_designator)
        designator_equal = bool(left and right and left.designators and left.designators == right.designators)
    if entry_rule == "planning_vs_building":
        components["permit"], tracking_differs = "missing", False
        kinds = kinds - {"permit"}
    linked = address in _LINKING_ADDRESS or (permit == "equal" and address != "ne")
    if not linked or address == "ne":
        return Relation("UNRELATED", (), components, kinds, suffix_entry, entry_rule, designator_equal, permit_one_char)
    if not kinds:
        return Relation("SAME", (), components, kinds, suffix_entry, entry_rule, designator_equal, permit_one_char)
    # rule 3: different valid APNs at an address that is only an intersection are evidence of two.
    left, right = fa.address, fb.address
    at_intersection = (left is not None and right is not None and left.intersection is not None
                       and right.intersection is not None and components["parcel"] == "differs")
    evidence = tuple(sorted(
        (["permit_differs"] if tracking_differs else [])
        + (["intersection_parcels_differ"] if at_intersection else [])
        + (["both_in_filing"] if fa.filing == fb.filing and not entry_rule else [])))
    return Relation("TWO_UNITS" if evidence else "NEAR", evidence, components, kinds, suffix_entry, entry_rule, designator_equal, permit_one_char)


# ---------------------------------------------------------------------------
# P4 frame-level identity evidence
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IdentityEvidence:
    """Direct row relations keyed by 1-based source positions, and the edge cases' counted records."""

    relations: dict
    groups: tuple
    context: Context
    record_of: object = None  # source position -> record mapping, to relate a pair on demand
    unrelated: frozenset = frozenset()  # pairs that were compared and read UNRELATED (the table keeps no others)
    positions: tuple = ()  # every eligible source position
    content_of: object = None  # source position -> the row but the geocoder columns, as a tuple of texts, in column order
    stage_counts: tuple = ()  # the edge cases' records among `positions` (`edge_case_counts`), set by apply_stage_rules


def _address_blocks(raw):
    """Use parsed street names and number sets as candidate keys."""
    address = _parse_address(raw)
    if address is None:
        return ()
    if address.intersection is not None:
        return (("intersection", address.intersection),)
    if address.numbers is None:
        return (("unnumbered", address.text),)
    name = "".join(address.name)
    if not address.fused_street:
        blocks = [("numbered", address.numbers, name)]
        if len(address.name) >= 2 and address.name[-1] in _SUFFIX:
            # convention 16: a street name that ends in a suffix word may be the other record's name with its
            # suffix missing (`7920 Great Cir` against `7920 Great Circle Dr.`)
            blocks.append(("numbered", address.numbers, "".join(address.name[:-1])))
        if address.locality_tail and not address.suffix:
            # convention 25(a): the name may end in the city, so each front of it is a candidate street
            blocks.extend(("numbered", address.numbers, "".join(address.name[:k])) for k in range(1, len(address.name)))
        return tuple(blocks)

    # A fused spelling may include the normal comparator's directions and suffix.
    names = {name}
    fused = "".join((address.predir, *address.name, address.postdir))
    directions = set(_COMPASS.values()) | {""}
    for head in directions:
        if not fused.startswith(head):
            continue
        rest = fused.removeprefix(head)
        for tail in directions:
            if rest.endswith(tail):
                street = rest.removesuffix(tail)
                names.add(street)
                names.update(street.removesuffix(suffix) for suffix in _SUFFIX if street.endswith(suffix))
    return tuple(("numbered", address.numbers, name) for name in sorted(names))


def _blocked_pairs(features):
    """`(later, earlier)` 1-based record pairs, as ints, that share a blocking key, sorted by later, then earlier.

    A record's keys are its permit and project-name keys in both forms and its `_address_blocks`, each under the
    first two characters of its filing. Keys are interned to ids only to group records; the order never reads an id,
    because ids follow set iteration order, which varies with the hash seed."""
    size = len(features.record_text)
    address_blocks = _per_distinct_value(features.record_text, _address_blocks)
    ids = {}
    holders, key_ids = array("q"), array("q")
    for k in range(size):
        scope = features.filing[k][:2]
        permits = features.permit_keys[k] + features.name_keys[k]
        keys = {(scope, "permit", form, value)
                for permit in permits for form, value in enumerate(permit[:2])}
        keys.update((scope, *block) for block in address_blocks[k])
        for key in keys:
            holders.append(k + 1)
            key_ids.append(ids.setdefault(key, len(ids)))
    del ids, address_blocks
    holders, key_ids = np.frombuffer(holders, dtype=np.int64), np.frombuffer(key_ids, dtype=np.int64)
    order = np.lexsort((holders, key_ids))
    holders, key_ids = holders[order], key_ids[order]
    starts = np.flatnonzero(np.r_[True, key_ids[1:] != key_ids[:-1]])
    run_start = np.repeat(starts, np.diff(np.r_[starts, len(key_ids)]))
    rank = np.arange(len(key_ids)) - run_start          # the number of earlier holders in the record's run
    later = np.repeat(holders, rank)
    offsets = np.arange(rank.sum()) - np.repeat(np.cumsum(rank) - rank, rank)
    earlier = holders[np.repeat(run_start, rank) + offsets]
    pairs = np.unique(later * (size + 1) + earlier)
    return zip((pairs // (size + 1)).tolist(), (pairs % (size + 1)).tolist())


def _stripped_column(values):
    """`_text_stripped` of every cell of a column, as a list. A column of text or of integers is converted once per
    distinct value (equal values of one such type have one text); any other column cell by cell."""
    codes, uniques = pd.factorize(values)
    kinds = {type(value) for value in uniques}
    if kinds <= {str} or (kinds and all(issubclass(kind, (int, np.integer)) and not issubclass(kind, (bool, np.bool_))
                                        for kind in kinds)):
        return _per_distinct_value(values, _text_stripped).tolist()  # a missing cell is the empty string
    return [_text_stripped(value) for value in values]


def build_row_identity(frame, *, source_positions=None, interpreted=None):
    """P4 evidence for eligible records. Connected groups narrow searches for direct relations.

    Address and permit keys discover unit candidates. A parcel or ordinary project-name value
    alone cannot link rows. Supply the eligible rows' 1-based prefilter positions after P2 filtering.
    Without them, source positions refer to input order, independent of DataFrame labels.
    `interpreted` maps (1-based row of `frame`, stage) to an interpreted date (rule 2): the records the pair rules read
    hold it in place of the entered date.
    """
    stage_columns = tuple(c for _, date, count in STAGES.values() for c in (date, count))
    names = ("JURIS_NAME", "CNTY_NAME", "PRIOR_APN", *_RECORD_SIDE_COLUMNS, *stage_columns)
    columns = {name: frame[name].to_numpy(copy=False) for name in names if name in frame}

    compared = dict(columns)
    for (row, stage), date in (interpreted or {}).items():
        date_col = STAGES[stage][1]
        if compared[date_col] is columns[date_col]:
            compared[date_col] = columns[date_col].copy()
        compared[date_col][row - 1] = date

    def row_at(src):
        return {name: values[src - 1] for name, values in compared.items()}

    base = record_features(compared, len(frame))

    sources = range(1, len(frame) + 1)
    if source_positions is None:
        source_positions = sources
    else:
        source_positions = tuple(source_positions)
        if len(source_positions) != len(frame):
            raise ValueError("source_positions must have one position per eligible row")
    ctx = build_context(_FrameRecords(compared, len(frame), base))
    features = context_features(base, compared, len(frame), ctx)
    sets = _UnionFind()

    relations = {}
    unrelated = set()
    for src, other in _blocked_pairs(features):
        relation = relate(row_at(other), row_at(src), ctx, features=(features.at(other - 1), features.at(src - 1)))
        if relation.verdict != "UNRELATED":
            relations[(source_positions[other - 1], source_positions[src - 1])] = relation
        else:
            unrelated.add((source_positions[other - 1], source_positions[src - 1]))
        if relation.verdict == "SAME":
            sets.union(src, other)

    groups = defaultdict(list)
    for src in sources:
        groups[sets.find(src)].append(source_positions[src - 1])
    by_position = {position: src for src, position in zip(sources, source_positions)}
    # R-1: the geocoder columns do not decide identity, so they do not order records either
    all_columns = [frame[name].to_numpy(copy=False) for name in frame if name not in IDENTITY_IGNORED_COLUMNS]
    contents = []  # every row's cells but the geocoder columns, as stripped text, built on the first call

    def content_of(position):
        if not contents:
            contents.extend(zip(*(_stripped_column(column) for column in all_columns)))
        return contents[by_position[position] - 1]

    return IdentityEvidence(relations, tuple(map(tuple, groups.values())), ctx,
                            lambda position: row_at(by_position[position]), frozenset(unrelated),
                            tuple(source_positions), content_of)


def _set_paths(base_dir: Path, output_dir: Path | None = None, input_path: Path | None = None) -> None:
    global _input_dir
    global _output_dir
    global apr_path
    global cleaned_path
    _input_dir = Path(base_dir).resolve()
    _output_dir = Path(output_dir).resolve() if output_dir is not None else _input_dir

    apr_path = Path(input_path).resolve() if input_path is not None else _input_dir / "tablea2.csv"
    cleaned_path = _output_dir / "tablea2_cleaned_parsefilter_repair.csv"


_set_paths(_REPO_ROOT)


# ---------------------------------------------------------------------------
# Loading: the export -> structure check -> all-text DataFrame
# ---------------------------------------------------------------------------

NULL_TOKEN = "NULL"


def _layout_count_cols(header):
    """Every stage's income-tier columns and stage total, in header order (() if there are none)."""
    if "VLOW_INCOME_DR" not in header or "NO_OTHER_FORMS_OF_READINESS" not in header:
        return ()
    wanted = {c for cols in stage_tier_cols(header).values() for c in cols} | set(PHASE_APR_COLS)
    return tuple(c for c in header if c in wanted)


def _whole_number_cols(header):
    cols = ("YEAR", *_layout_count_cols(header), "EXTR_LOW_INCOME_UNITS", "DEM_DES_UNITS",
            "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES")
    return tuple(c for c in cols if c in header)


_CANONICAL_INTEGER = r"0|-?[1-9][0-9]*"


def _whole_number_table(table, header):
    """`table` with YEAR and the other whole-number columns as int64 where they round-trip.

    A column round-trips when every present cell is the canonical text of an int64-sized integer
    (no sign other than a leading minus, no leading zeros, at most 18 characters): the same cells
    for which `str(int(cell)) == cell`, tested on the text with one anchored match.
    """
    for col in _whole_number_cols(header):
        index = table.schema.get_field_index(col)
        cells = table.column(index)
        canonical = pc.all(pc.match_substring_regex(cells, f"^(?:{_CANONICAL_INTEGER})$"), min_count=0).as_py()
        if canonical and pc.all(pc.less_equal(pc.utf8_length(cells), 18), min_count=0).as_py():
            table = table.set_column(index, col, pc.cast(cells, pa.int64()))
    return table


class InputStructureError(ValueError):
    """The export is not a CSV the cleaning can read as written."""


# The 69-column export every ruling and edge case were made on, in its order. `main` stops on any
# other header: a column the rules read that is missing would otherwise read as blank, and a whole-row comparison
# over other columns would quietly compare something else.
EXPORT_HEADER = ("JURIS_NAME", "CNTY_NAME", "YEAR", "PRIOR_APN", "APN", "STREET_ADDRESS", "PROJECT_NAME",
    "JURS_TRACKING_ID", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "ACUTELY_LOW_INCOME_NDR",
    "EXTREMELY_LOW_INCOME_DR", "EXTREMELY_LOW_INCOME_NDR", "VLOW_INCOME_DR", "VLOW_INCOME_NDR", "LOW_INCOME_DR",
    "LOW_INCOME_NDR", "MOD_INCOME_DR", "MOD_INCOME_NDR", "ABOVE_MOD_INCOME", "ENT_APPROVE_DT1", "NO_ENTITLEMENTS",
    "BP_ACUTELY_LOW_INCOME_DR", "BP_ACUTELY_LOW_INCOME_NDR", "BP_EXTREMELY_LOW_INCOME_DR",
    "BP_EXTREMELY_LOW_INCOME_NDR", "BP_VLOW_INCOME_DR", "BP_VLOW_INCOME_NDR", "BP_LOW_INCOME_DR",
    "BP_LOW_INCOME_NDR", "BP_MOD_INCOME_DR", "BP_MOD_INCOME_NDR", "BP_ABOVE_MOD_INCOME", "BP_ISSUE_DT1",
    "NO_BUILDING_PERMITS", "CO_ACUTELY_LOW_INCOME_DR", "CO_ACUTELY_LOW_INCOME_NDR", "CO_EXTREMELY_LOW_INCOME_DR",
    "CO_EXTREMELY_LOW_INCOME_NDR", "CO_VLOW_INCOME_DR", "CO_VLOW_INCOME_NDR", "CO_LOW_INCOME_DR",
    "CO_LOW_INCOME_NDR", "CO_MOD_INCOME_DR", "CO_MOD_INCOME_NDR", "CO_ABOVE_MOD_INCOME", "CO_ISSUE_DT1",
    "NO_OTHER_FORMS_OF_READINESS", "EXTR_LOW_INCOME_UNITS", "APPROVE_SB35", "HISTORIC_SITES", "INFILL_UNITS",
    "FIN_ASSIST_NAME", "DR_TYPE", "NO_FA_DR", "TERM_AFF_DR", "DEM_DES_UNITS", "DEM_OR_DES_UNITS",
    "DEM_DES_UNITS_OWN_RENT", "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES",
    "DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION", "NOTES", "LATITUDE", "LONGITUDE", "STD_ADDRESS",
    "SCORE")
# The export the matrix's line numbers refer to (MX1): its date and the SHA-256 of `tablea2.csv`. `record_header` labels
# the record column with the date only when the input is this file.
EXPORT_DATE = "2026-12-05"
EXPORT_SHA256 = "873ab447bd712103fd1f4f62e6a4d66db65ea5d21cf26ec0b99e322372301281"


def check_export_header(header):
    """Stop unless `header` is `EXPORT_HEADER`, naming the missing and extra columns, or the first out of order."""
    header = tuple(header)
    if header == EXPORT_HEADER:
        return
    missing = [name for name in EXPORT_HEADER if name not in header]
    extra = [name for name in header if name not in EXPORT_HEADER]
    if missing or extra:
        raise InputStructureError(f"the export's columns are not the {len(EXPORT_HEADER)}-column layout the rulings "
                                  f"were made on: missing {missing or 'none'}; extra {extra or 'none'}")
    first = next(i for i, (a, b) in enumerate(zip(header, EXPORT_HEADER)) if a != b)
    raise InputStructureError(f"the export's column {first + 1} is {header[first]}, expected {EXPORT_HEADER[first]}")


def _check_structure(path):
    """Reject the file at `path` unless every record reads as written, naming the physical line of the first that does
    not: the text must be UTF-8 without a NUL byte (pandas and pyarrow would drop or reject it), every record must have
    the header's field count, and no field may hold a carriage return (csv.reader and pyarrow read one differently).
    Each header name must be unique, non-blank, without surrounding spaces and on one line, so every name the
    script looks up matches exactly one column. A leading byte order mark is dropped, as `_read_records` drops it.
    Blank lines hold no record and are skipped, as pyarrow skips them. Returns the header."""
    line = 0

    def numbered(fh):
        nonlocal line
        for line, text in enumerate(fh, 1):
            if "\x00" in text:
                raise InputStructureError(f"{path}: line {line} holds a NUL byte")
            yield text

    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(numbered(fh), strict=True)
            header = next(reader, None)
            if not header:
                raise InputStructureError(f"{path}: no header")
            for name in header:
                if not name.strip() or name != name.strip() or "\r" in name or "\n" in name:
                    raise InputStructureError(f"{path}: header name {name!r} is blank, has surrounding spaces "
                                              "or spans lines")
            if len(set(header)) != len(header):
                repeated = sorted({name for name in header if header.count(name) > 1})
                raise InputStructureError(f"{path}: header names repeat: {', '.join(repeated)}")
            start = reader.line_num + 1
            for fields in reader:
                if fields:
                    if len(fields) != len(header):
                        raise InputStructureError(f"{path}: the record at line {start} has {len(fields)} fields; "
                                                  f"the header has {len(header)}")
                    # with newline="" a carriage return inside a field also ends a physical line
                    if reader.line_num > start and any("\r" in field for field in fields):
                        raise InputStructureError(f"{path}: the record at line {start} holds a carriage return "
                                                  "inside a field")
                start = reader.line_num + 1
    except UnicodeDecodeError as error:
        raise InputStructureError(f"{path}: not UTF-8 after line {line}: {error}") from error
    except csv.Error as error:
        raise InputStructureError(f"{path}: line {line}: {error}") from error
    return header


def _read_records(path, header):
    """The CSV at `path` as a frame, once `_check_structure` has passed: a blank cell and the export's `NULL` marker are
    missing, the whole-number columns that round-trip are Int64, and every other column is `string[pyarrow]`, with no
    Python object per cell.

    pyarrow reads every column as text. Only a blank cell and `NULL` are missing: default NA parsing would blank a
    literal "N/A", "n/a", "NA", "None" or "null" that the source file actually holds.
    """
    # utf-8-sig drops a BOM and csv.reader on the open file keeps a quoted newline in a header name,
    # so the names match the ones pyarrow reads.
    with open(path, encoding="utf-8-sig", newline="") as fh:
        names = next(csv.reader(fh))
    table = pacsv.read_csv(
        path,
        read_options=pacsv.ReadOptions(),
        parse_options=pacsv.ParseOptions(newlines_in_values=True),
        convert_options=pacsv.ConvertOptions(column_types={name: pa.string() for name in names},
                                             strings_can_be_null=True, null_values=["", NULL_TOKEN]))
    return _arrow_frame(_whole_number_table(table, header))


def _arrow_frame(table):
    """`table` as a frame: int64 columns Int64, text columns `string[pyarrow]`."""
    return table.to_pandas(types_mapper={pa.string(): pd.StringDtype("pyarrow"), pa.large_string(): pd.StringDtype("pyarrow"),
                                         pa.int64(): pd.Int64Dtype()}.get, self_destruct=True)


def load_records(path):
    """The export at `path` as a frame: `_check_structure`, then `_read_records`."""
    return _read_records(path, _check_structure(path))


def _print_summary_block(metrics):
    print("\n" + "=" * 70)
    print("PARSEFILTER REPAIR SUMMARY")
    print("=" * 70)
    for key, value in metrics:
        print(f"{key:<45} {value}")
    print("=" * 70)


# ---- Stage engine (P5-P8): date readings, rows, cells, granularity, materialize and write ----------
# A stage counts in the year of its own date (rule 9). An entered date that is a typo is read under an
# interpretation (a `date-reading` edge case; `date_readings`) for counting only; the cell keeps its entered value (Diego, 2026-11-25: log entry
# errors, never rewrite them). Entry point: `apply_stage_rules`.

# The record identity of a verification-log record (openspec, Outputs item 4).
_LOG_IDENTITY = ("JURIS_NAME", "CNTY_NAME", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID", "PROJECT_NAME",
                 "UNIT_CAT", "TENURE")
VERIFICATION_COLUMNS = ("src", *_LOG_IDENTITY, "filing_year", "stage", "stage_date", "stage_count",
                        "action", "rule", "destination_year", "related_src", "note")
TYPO_COLUMNS = (_LOG_IDENTITY[:2] + ("YEAR",) + _LOG_IDENTITY[2:]
                + ("stage", "kind", "value_as_entered", "interpreted_value", "reason", "source"))


class LogRecord(namedtuple("LogRecord", VERIFICATION_COLUMNS)):
    """One verification-log record: a tuple in `VERIFICATION_COLUMNS` order (a dict per record held 243k dicts of 18
    keys until the end of the run). A field also reads by name, `record["src"]`, as the log's consumers read it."""
    __slots__ = ()

    def __getitem__(self, key):
        return getattr(self, key) if isinstance(key, str) else tuple.__getitem__(self, key)


def date_readings(cases):
    """The reviewed date readings among the resolved edge cases `cases` (`resolve_edge_cases`), in file order: per
    reading its edge case `id`, `src` (the 1-based position of its row in the frame the cases were resolved against),
    `stage`, `date_as_entered`, `interpreted_date` and `reason` (the case's decision)."""
    return [{"id": case["id"], "src": record["src"], "stage": record["stage"], "reason": case["decision"],
             "date_as_entered": record["date_as_entered"], "interpreted_date": record["interpreted_date"]}
            for case in cases if case.get("category") == DATE_READING for record in case["records"]]


def _text_raw(value):
    return "" if value is None or value is pd.NA or (not isinstance(value, str) and pd.isna(value)) else str(value)


def interpret_dates(df, readings):
    """P2b: ({(0-based row, stage): interpreted date}, change records). `readings` are `date_readings` whose `src` is the
    1-based position of the row in `df`; the cell must hold the date as entered (ValueError naming the edge case
    otherwise). `df` is not changed; each application is one `record_flagged` record with note
    `date_interpreted: <entered> -> <interpreted>: <reason>`."""
    overrides, log = {}, []
    for reading in readings:
        pos, stage = reading["src"] - 1, reading["stage"]
        _, date_col, count_col = STAGES[stage]
        if _text_raw(df.iloc[pos][date_col]) != reading["date_as_entered"]:
            raise ValueError(f"edge case {reading['id']}: the {stage} date of row {reading['src']} is "
                             f"{_text_raw(df.iloc[pos][date_col])!r}, not {reading['date_as_entered']!r}")
        overrides[(pos, stage)] = reading["interpreted_date"]
        record = {"src": pos + 1, **{c: _text_raw(df.iloc[pos][c]) for c in _LOG_IDENTITY},
                  "filing_year": _norm_key("YEAR", df.iloc[pos]["YEAR"]), "stage": stage,
                  "stage_date": reading["date_as_entered"], "stage_count": _text_raw(df.iloc[pos][count_col]),
                  "action": "record_flagged", "rule": "", "destination_year": "", "related_src": "",
                  "note": f"date_interpreted: {reading['date_as_entered']} -> {reading['interpreted_date']}: {reading['reason']}"}
        log.append(record)
    return overrides, log


def build_cells(df, overrides=None, *, valid_years=VALID_YEARS):
    """P3: one record per cell of `df`, a DataFrame with `src` (1-based row), `stage`, `date` (as entered),
    `count`, `date_year` (the attributed year, the year of `overrides[(0-based row, stage)]` where an
    interpretation applies; <NA> for an undated cell), `compared` (the date P6 compares: the interpreted date where
    an interpretation applies, else `date`; rule 2), `filing_year`, `in_year`, `in_window`, `undated` and `tiers` (tuple of
    (column, integer value) for the stage's income-tier columns, 0 where a value is not an integer).
    A cell is a positive integer count with a readable date (`_stage_active_cells`); a positive
    count with no readable date, in a row with an integer YEAR, is an undated cell."""
    overrides = overrides or {}
    year, year_ok = _safe_int_array(df["YEAR"])
    tier_cols = stage_tier_cols(df.columns)
    parts = []
    for stage, (prefix, date_col, count_col) in STAGES.items():
        active, date_year = _stage_active_cells(df, date_col, count_col, year_ok)
        count, count_ok = _safe_int_array(df[count_col])
        undated = year_ok & count_ok & (count > 0) & ~active
        compared = np.array([_text_raw(v) for v in df[date_col].to_numpy()], dtype=object)
        for (pos, name), interpreted in overrides.items():
            if name == stage and active[pos]:
                date_year[pos] = extract_year_from_date(interpreted)
                compared[pos] = interpreted
        keep = np.flatnonzero(active | undated)
        tier_fields = tier_cols[prefix]
        tiers = [_safe_int_array(df[c]) for c in tier_fields]
        tier_patterns = {}
        tier_values = []
        for i in keep:
            vector = tuple(int(v[i]) if ok[i] else 0 for v, ok in tiers)
            # Most cells share a tier pattern. Keep the immutable pairs once within each stage.
            if vector not in tier_patterns:
                tier_patterns[vector] = tuple(zip(tier_fields, vector))
            tier_values.append(tier_patterns[vector])
        date_year_kept = pd.array(np.where(active[keep], date_year[keep], 0), dtype="Int64")
        date_year_kept[undated[keep]] = pd.NA
        parts.append(pd.DataFrame({
            "src": keep + 1, "stage": stage, "date": [_text_raw(v) for v in df[date_col].to_numpy()[keep]],
            "compared": compared[keep],
            "count": count[keep], "date_year": date_year_kept, "filing_year": year[keep],
            "in_year": active[keep] & (date_year[keep] == year[keep]),
            "in_window": active[keep] & np.isin(date_year[keep], list(valid_years)),
            "undated": undated[keep], "tiers": tier_values}))
    cells = pd.concat(parts, ignore_index=True)
    cells["_order"] = cells["stage"].map({name: i for i, name in enumerate(STAGES)})
    return cells.sort_values(["src", "_order"], kind="stable").drop(columns="_order").reset_index(drop=True)


# Diego's R-1 and rule 7 rulings: "identical" ignores HCD's geocoder columns. They are left out of every whole-row
# comparison and of the row text that orders records in the triangle step; they are carried to the output unchanged.
IDENTITY_IGNORED_COLUMNS = frozenset({"LATITUDE", "LONGITUDE", "STD_ADDRESS", "SCORE"})
SAME_FILING_ONE_DATE_DIFFERS = "one_unit_unless_evidence"

_DATE_FALLBACK_NOTE = "missing_fact=which date is true; source=jurisdiction permit record"


@dataclass(frozen=True)
class RowDisposition:
    action: str
    rule: str
    related_src: int | None = None
    note: str = ""


@dataclass(frozen=True)
class CopyTypo:
    src: int
    related_src: int
    field: str
    value_as_entered: str
    rule: str
    reason: str = ""
    interpreted: str = ""


@dataclass(frozen=True)
class RowRuleResult:
    row_dispositions: dict[int, tuple[RowDisposition, ...]]
    copy_typos: tuple[CopyTypo, ...]
    separate: frozenset = frozenset()  # (a, b, stage): same-filing rows whose counts differ while the dates agree (rule 7)


def _exact_groups(frame, columns):
    """Group repeated filed values by position, converting only the candidate rows to text."""
    repeated = np.flatnonzero(frame.duplicated(subset=list(columns), keep=False).to_numpy())
    groups = defaultdict(list)
    for offset, values in zip(repeated, _cell_values(frame.iloc[repeated].loc[:, list(columns)])):
        groups[tuple(values)].append(offset)
    return groups.values()


def _values_conflict(name, first, second):
    """rule 3 logging: a field conflicts only when both values are present and differ after normalization
    (APN digits with the `000` tolerance, year as a number, text trimmed, spaced once and case-folded)."""
    first, second = first.strip(), second.strip()
    if not first or not second:
        return False
    if name in ("APN", "PRIOR_APN"):
        x, y = _apn_digits(first), _apn_digits(second)
        return not _same_parcel(x, y) if x and y else first.casefold() != second.casefold()
    if name == "YEAR":
        return safe_int(first) != safe_int(second)
    return " ".join(first.casefold().split()) != " ".join(second.casefold().split())


@functools.lru_cache(maxsize=None, typed=True)  # pair checks re-read both records; cleared per jurisdiction
def _missing_value(name, value):
    """Identity item 1 for one cell: blank or a missing token (`N/A`, `NA`, `NONE`, `NULL`); for the
    identifier columns also a value with no digit, a tracking-id placeholder or a placeholder or all-zero APN."""
    text = _text_stripped(value)
    if not text or _is_missing_token(text):
        return True
    if name == "JURS_TRACKING_ID":
        return not re.search(r"\d", text) or re.sub(r"[^A-Z0-9]", "", text.upper()) in _TRACKING_PLACEHOLDERS
    if name in ("APN", "PRIOR_APN"):
        return parcel_state(text) == "missing"
    return False


def _missing_by_code(name, uniques, codes):
    """Boolean array: the cell, given as an index into `uniques` (-1 is a missing cell), is missing under identity
    item 1 (see `_missing_value`)."""
    flags = np.array([_missing_value(name, value) for value in uniques] + [True], dtype=bool)
    return flags[codes]


def _missing_cells(column, name):
    """Boolean array: the cell is missing under identity item 1 (see `_missing_value`)."""
    codes, uniques = pd.factorize(column.astype(object))
    return _missing_by_code(name, uniques, codes)


def _ordered_pair(a, b):
    return (a, b) if a < b else (b, a)


def select_same_filing_survivor(left, right, dates_supported_elsewhere):
    """Return the source and fallback note using the rule 7 order for two P3 cells."""
    for supports in (
        (left.date in dates_supported_elsewhere, right.date in dates_supported_elsewhere),
        (left.in_year, right.in_year),
    ):
        if supports[0] != supports[1]:
            return (left.src if supports[0] else right.src), ""
    return min(left.src, right.src), _DATE_FALLBACK_NOTE


def _matched_later_filing_dates(a, b, stage, cells_at, other_filing_neighbors, evidence, removed):
    """Read stage/date/count agreement from rows directly linked to both copies."""
    a_cell, b_cell = cells_at[a, stage], cells_at[b, stage]
    matches = defaultdict(set)
    for other in other_filing_neighbors.get(a, ()):
        cell = cells_at.get((other, stage))
        if (other in removed or cell is None or cell.undated
                or cell.count != a_cell.count or cell.date not in (a_cell.date, b_cell.date)):
            continue
        peer = evidence.relations.get(_ordered_pair(b, other))
        if peer is not None and peer.verdict == "SAME":
            matches[cell.filing_year].add(cell.date)
    return matches


def _one_date_merges(date_pairs, cells, other_filing_neighbors, evidence, removed, case_counted=frozenset()):
    """Resolve every pair's evidence before applying merges in input order. When one row of a pair is a residence a
    case counts (`case_counted`, rule 4), that row is the survivor: the edge case names it as the counted record."""
    if not date_pairs:
        return
    sources = {src for pair in date_pairs for src in pair}
    relevant = sources | {other for src in sources for other in other_filing_neighbors.get(src, ())}
    cells_at = {(cell.src, cell.stage): cell for cell in cells.loc[cells["src"].isin(relevant)].itertuples(index=False)}
    choices = {}
    for (a, b), stage in sorted(date_pairs.items()):
        left, right = (cells_at.get((src, stage)) for src in (a, b))
        if left is None or right is None or left.undated or right.undated:
            continue
        matches = _matched_later_filing_dates(a, b, stage, cells_at, other_filing_neighbors, evidence, removed)
        if any(len(dates) == 2 for dates in matches.values()):
            continue
        survivor, note = select_same_filing_survivor(left, right, set().union(*matches.values()))
        named = [src for src in (a, b) if src in case_counted]
        if len(named) == 1:
            survivor, note = named[0], "case_counted"
        d1t = len(left.date) == len(right.date) and sum(x != y for x, y in zip(left.date, right.date)) == 1
        rule = "d1t" if d1t else "same_filing_one_date"
        choices[a, b] = (stage, survivor, rule, note)

    members = {}
    for (a, b), (stage, survivor, rule, note) in choices.items():
        if a in removed or b in removed:
            continue
        group_a, group_b = members.get(a, (a,)), members.get(b, (b,))
        if any(choices.get(_ordered_pair(x, y), (None,))[0] != stage for x in group_a for y in group_b):
            continue
        loser = b if survivor == a else a
        members[survivor] = group_a + group_b
        yield loser, RowDisposition("row_deduplicated", rule, survivor, note), (a, b)


def resolve_rows(frame, cells, evidence, *, source_positions=None, row_copies=()):
    """P5 row verdicts for the P2-eligible frame and P3/P4 evidence.

    With a filtered frame, pass the original 1-based source positions and use them
    in the cell table too. Missing dispositions mean the row stays. The caller
    writes the typo payloads later.
    """
    positions = range(1, len(frame) + 1) if source_positions is None else tuple(source_positions)
    offsets = {src: offset for offset, src in enumerate(positions)}
    years, _ = _safe_int_array(frame["YEAR"])
    core_columns = [name for name in frame if name not in IDENTITY_IGNORED_COLUMNS]
    cross_filing = defaultdict(list)
    for (a, b), relation in evidence.relations.items():
        if relation.verdict == "SAME" and years[offsets[a]] != years[offsets[b]]:
            cross_filing[a].append(b)
            cross_filing[b].append(a)

    removed, flags, typos = {}, defaultdict(set), []

    def copy_row(loser, survivor, field, rule):
        removed[loser] = RowDisposition("row_deduplicated", rule, survivor)
        typos.append(CopyTypo(loser, survivor, field, _text_raw(frame.iloc[offsets[loser]][field]), rule))

    street = frame["STREET_ADDRESS"].to_numpy(copy=False)
    for (a, b), relation in sorted(evidence.relations.items()):
        if relation.suffix_entry:  # convention 16: the suffix difference is an entry error to log
            # a misspelled suffix (`CICLE`) is the entry error on its own record; otherwise the later record is logged
            bad, good = (a, b) if _MISSPELLED_SUFFIX.search(_text_raw(street[offsets[a]]).upper()) else (b, a)
            typos.append(CopyTypo(bad, good, "STREET_ADDRESS", _text_raw(street[offsets[bad]]), "address_suffix_entry",
                                  f"street suffix differs from source {good}", _text_raw(street[offsets[good]])))
        if relation.permit_one_char:  # rule 3: the permit id difference is an entry error to log
            typos.append(CopyTypo(b, a, "JURS_TRACKING_ID", _text_raw(frame.iloc[offsets[b]]["JURS_TRACKING_ID"]),
                                  "permit_id_one_char", f"permit id differs by one character from source {a}",
                                  _text_raw(frame.iloc[offsets[a]]["JURS_TRACKING_ID"])))

    for bad, good, field in row_copies:  # the `row-copy` edge cases (`row_copy_pairs`)
        copy_row(bad, good, field, "malformed_apn_copy")

    tracks = frame["JURS_TRACKING_ID"].to_numpy(copy=False)
    addresses = frame["STREET_ADDRESS"].to_numpy(copy=False)
    names = frame["PROJECT_NAME"].to_numpy(copy=False)
    has_coordinates = {"LATITUDE", "LONGITUDE"} <= set(frame)
    coords = tuple(frame[name].to_numpy(copy=False) for name in ("LATITUDE", "LONGITUDE")) if has_coordinates else ()

    def coordinates_repeat(src):
        landed = tuple(_text_raw(values[offsets[src]]) for values in coords)
        return bool(landed) and all(v.strip() for v in landed) and any(
            landed == tuple(_text_raw(values[offsets[other]]) for values in coords)
            for other in cross_filing.get(src, ()))

    @functools.cache
    def unlabeled(src):
        """rule 5's exception: no permit (project numbers removed) and no street address with a house number.
        Depends on the record alone, so it is cached per src: the rule 6 copy test below asks it for the same
        rows once per column, and building a pandas row is the slow part."""
        offset = offsets[src]
        row = frame.iloc[offset]
        ctx_record = {"JURIS_NAME": row["JURIS_NAME"], "YEAR": years[offset]}
        projects = evidence.context.projects_of(ctx_record)
        text = _record_text(row)
        permit = permit_key(tracks[offset], projects) or _project_name_key(names[offset], projects, text)
        address = _parse_address(text)
        return not permit and (address is None or address.numbers is None)

    # a record an edge case counts is a residence the case names (rule 4: identical unnumbered rows count as filed), so rule 5
    # never removes it as a repeat
    each_row = {row[0] for entry in getattr(evidence, "stage_counts", ()) for row in entry["rows"] if row[1]}
    for group in _exact_groups(frame, core_columns):
        sources = [positions[offset] for offset in group if positions[offset] not in removed and positions[offset] not in each_row]
        if len(sources) < 2:
            continue
        if unlabeled(sources[0]):
            for src in sources:
                flags[src].add("unlabeled_identical_row")
            continue
        survivor = next((src for src in sources if coordinates_repeat(src)), sources[0])
        for src in sources:
            if src != survivor:
                removed[src] = RowDisposition("row_deduplicated", "identical_row", survivor)

    # Copies (rule 6, 2026-11-29): a row identical to another except one blank column, any column, merges into
    # the first intact row in file order; the blank field is logged. Rows are compared through per-column
    # codes: the sum of per-column hashes minus the tested column's hash finds the candidates, and the
    # codes of the other columns confirm each group exactly.
    codes = np.empty((len(frame), len(core_columns)), dtype=np.int64)
    column_hash = np.empty(codes.shape, dtype=np.uint64)
    rng = np.random.default_rng(0)
    text_values = {}  # a text or integer column's distinct values as text, in code order
    for j, name in enumerate(core_columns):
        codes[:, j], uniques = pd.factorize(frame[name].astype("string"))
        if isinstance(frame[name].dtype, (pd.StringDtype, pd.Int64Dtype)):
            text_values[j] = uniques
        column_hash[:, j] = (codes[:, j] + 2).astype(np.uint64) * (rng.integers(1, 2**62, dtype=np.uint64) | np.uint64(1))
        column_hash[:, j] ^= column_hash[:, j] >> np.uint64(29)
    row_hash = column_hash.sum(axis=1, dtype=np.uint64)
    for j, name in enumerate(core_columns):
        if j in text_values:  # `_missing_cells` read through the codes: the text of an integer is the cell's text
            blank_cells = _missing_by_code(name, text_values[j], codes[:, j])
        else:
            blank_cells = _missing_cells(frame[name], name)
        if not blank_cells.any() or blank_cells.all():
            continue
        is_id = name == "JURS_TRACKING_ID"
        keys = row_hash - column_hash[:, j]
        # a group acts only when it holds a blank row and an intact row, so only keys both kinds carry are grouped
        candidates = np.flatnonzero(np.isin(keys, keys[blank_cells]) & np.isin(keys, keys[~blank_cells]))
        others = [k for k in range(len(core_columns)) if k != j]
        groups = defaultdict(list)
        for offset in candidates:
            groups[tuple(codes[offset, others])].append(offset)
        for group in groups.values():
            # rule 6: a row that carries no non-project permit id and no street address with a house number is not
            # a copy of anything (rule 5 counts it one per row); the test is the row's own, and the rows of a group differ in one column only
            intact = next((o for o in group if not blank_cells[o] and positions[o] not in removed), None)
            if intact is None:
                continue
            blank = [o for o in group if blank_cells[o] and positions[o] not in removed and not unlabeled(positions[o])]
            if blank:
                for offset in blank:
                    copy_row(positions[offset], positions[intact], name,
                             "blank_id_copy" if is_id else "blank_field_copy")

    stage_dates = {stage: frame[date].to_numpy(copy=False) for stage, (_, date, _) in STAGES.items()}
    stage_counts = {stage: _safe_int_array(frame[count]) for stage, (_, _, count) in STAGES.items()}
    date_pairs = {}
    count_pairs = []
    for (a, b), relation in evidence.relations.items():
        if relation.verdict != "SAME" or a in removed or b in removed:
            continue
        if a in each_row and b in each_row:
            continue  # both rows are residences a case names (feature 11): rule 7 does not merge them
        left, right = offsets[a], offsets[b]
        if years[left] != years[right]:
            continue
        differing_dates = []
        for stage, dates in stage_dates.items():
            first, second = _text_raw(dates[left]), _text_raw(dates[right])
            if first != second:
                differing_dates.append(stage)
            else:
                counts, valid = stage_counts[stage]
                if first and valid[left] and valid[right] and counts[left] != counts[right]:
                    count_pairs.append((a, b, stage))  # flagged below, unless rule 7 merges one of the two away
        if (SAME_FILING_ONE_DATE_DIFFERS != "one_unit_unless_evidence" or len(differing_dates) != 1
                or any("unlabeled_identical_row" in flags.get(src, ()) for src in (a, b))
                or unlabeled(a) or unlabeled(b)):
            continue
        stage = differing_dates[0]
        _, date_col, _ = STAGES[stage]
        # the rows' other cells are equal exactly when their rule 6 codes are: a code is the cell's text, -1 when missing
        unchanged = [k for k, name in enumerate(core_columns) if name != date_col]
        if np.array_equal(codes[left, unchanged], codes[right, unchanged]):
            date_pairs[a, b] = stage

    merged_at = {}  # row -> the pair whose rule 7 merge removed it
    for loser, change, pair in _one_date_merges(date_pairs, cells, cross_filing, evidence, removed, each_row):
        removed[loser] = change
        merged_at[loser] = pair
    separate = set()
    for a, b, stage in count_pairs:
        # rule 7 compares the pairs in input order, each merge removing its row on the spot: a pair is flagged unless an
        # earlier pair's merge removed one of its rows (a later merge leaves the flag on the surviving row)
        if any(src in removed and (src not in merged_at or merged_at[src] < (a, b)) for src in (a, b)):
            continue
        for src in (a, b):
            if src not in removed:
                flags[src].add("same_filing_count_differs")
        if a not in removed and b not in removed:
            separate.add((min(a, b), max(a, b), stage))

    conflict_columns = ["YEAR", "APN", "PRIOR_APN", "STREET_ADDRESS", "JURS_TRACKING_ID", "PROJECT_NAME", "TENURE",
                        "NOTES", *(date for _, date, _ in STAGES.values())]
    conflict_columns = [name for name in conflict_columns if name in frame]
    # One cell by position (`iat`), not a whole pandas row per cell: the row build was the cost of this loop.
    column_at = {name: frame.columns.get_loc(name) for name in conflict_columns}
    for (a, b), relation in sorted(evidence.relations.items()):
        if relation.entry_rule and a not in removed and b not in removed:
            # rule 3: every value that conflicts between the merged records is logged as entered.
            for name in conflict_columns:
                first = _text_raw(frame.iat[offsets[a], column_at[name]])
                second = _text_raw(frame.iat[offsets[b], column_at[name]])
                if _values_conflict(name, first, second):
                    typos.append(CopyTypo(b, a, name, second, "duplicate_entry_conflict",
                                          f"{name} differs from source {a} ({relation.entry_rule})", first))

    def final_survivor(src):
        while src in removed:
            src = removed[src].related_src
        return src

    rows = {}
    for src in sorted(set(removed) | set(flags)):
        changes = [RowDisposition("record_flagged", rule) for rule in sorted(flags[src])]
        if src in removed:
            changes.append(replace(removed[src], related_src=final_survivor(src)))
        rows[src] = tuple(changes)
    return RowRuleResult(rows, tuple(replace(typo, related_src=final_survivor(typo.src)) for typo in typos),
                         frozenset(separate))


@dataclass(frozen=True, slots=True)
class CellDisposition:
    """A P6 action for a live (source, stage) cell, consumed by T5 and T6."""

    action: str
    rule: str
    destination_year: int | None = None
    related_src: int | None = None
    note: str = ""
    flags: tuple[str, ...] = ()


def _cell_value(cell):
    """The value P6 compares (rule 2: an interpreted cell compares by its interpreted date)."""
    return cell.compared, cell.count


def _j1_choice(cells):
    """Diego's rule 9 ruling (2026-11-25), using the rule 7 choice within a filing."""
    by_filing = defaultdict(list)
    for cell in cells:
        by_filing[cell.filing_year].append(cell)
    selected = {}
    for filing, members in by_filing.items():
        if len({_cell_value(cell) for cell in members}) == 1:
            selected[filing] = (members[0], "")
            continue
        supported = {_cell_value(cell) for cell in cells if cell.filing_year != filing}
        own_values = [_cell_value(cell) for cell in members]
        agreed = {value for value in own_values if value in supported}
        if len(agreed) == 1:
            selected[filing] = (members[own_values.index(next(iter(agreed)))], "")
        else:
            selected[filing] = (members[0], _DATE_FALLBACK_NOTE)
    first, last = selected[min(selected)], selected[max(selected)]
    return first if first[0].in_window else last if last[0].in_window else (None, "")


def _triangle_dropped_links(relations, live, evidence=None, interpreted=None):
    """rule 9 ownership and the rule 9 guard, in the reference's procedure (the reference is canonical).

    Records are every eligible row, not only those holding a counted cell. A record linked as the same project
    (SAME, or NEAR without evidence and without `unit_ne`) to two groups of records that are two projects
    (TWO_UNITS, UNRELATED, `unit_ne`) belongs to exactly one: the candidates are narrowed by each key that names
    some of them (permit key, unit designator, most shared stage events, parcel, a SAME link over a NEAR link),
    then the earliest filing and the lowest source decide. The links to the other conflicting groups that are two
    projects with the owner's group drop. Records are taken in a file-independent order (filing year, then the whole
    row) and the decisions repeat until none changes. Then rule 9: SAME links are taken in rule 9's ranking order
    (permit key, designator, shared stage events, parcel, canonical order) and a link that would join two groups
    holding a two-project pair is refused. `interpreted` maps (src, stage) to an interpreted date, which a shared
    stage event holds in place of the entered date (rule 2). Returns the dropped links."""
    interpreted = interpreted or {}
    record_of = getattr(evidence, "record_of", None)
    content_of = getattr(evidence, "content_of", None)
    unrelated = getattr(evidence, "unrelated", None)

    def record(src):
        return record_of(src) if record_of is not None else {}

    year_cache = {}

    def year_of(src):
        if src not in year_cache:
            year_cache[src] = safe_int(record(src).get("YEAR"))
            if year_cache[src] is None:
                year_cache[src] = 0
        return year_cache[src]

    nb = defaultdict(dict)
    same_set = set()
    same_adj = defaultdict(set)  # v in same_adj[u] exactly when pair_key(u, v) is in same_set
    for (a, b), relation in relations.items():
        if (relation.components.get("address") != "unit_ne"
                and (relation.verdict == "SAME" or relation.verdict == "NEAR" and not relation.evidence)):
            nb[a][b] = nb[b][a] = relation
            if relation.verdict == "SAME":
                same_set.add((a, b))
                if a < b:
                    same_adj[a].add(b)
                    same_adj[b].add(a)

    related = {}

    def pair_key(p, q):
        return (p, q) if p < q else (q, p)

    def two_projects(p, q):
        key = pair_key(p, q)
        relation = relations.get(key)
        if relation is None:
            if unrelated is not None and key in unrelated:  # compared by blocking and UNRELATED: two projects
                return True
            if key not in related:  # never compared by blocking: relate the pair on demand
                related[key] = (record_of is None or relate(
                    record(key[0]), record(key[1]), evidence.context))
            relation = related[key]
            if relation is True:
                return True
        return relation.verdict in ("TWO_UNITS", "UNRELATED") or relation.components.get("address") == "unit_ne"

    stage_events = {}  # src -> per stage (date, count): the date interpreted where `interpreted` holds one

    def events_of(src):
        events = stage_events.get(src)
        if events is None:
            r = record(src)
            events = stage_events[src] = tuple(
                (interpreted.get((src, stage), date), count)
                for stage, (date, count) in zip(STAGES, _stage_cells(r)))
        return events

    shared_count = {}

    def shared(a, b):
        """Stage events the two records share: an equal non-blank date and an equal positive count."""
        key = pair_key(a, b)
        total = shared_count.get(key)
        if total is None:
            total = shared_count[key] = sum(
                1 for (date, count), (other_date, other_count) in zip(events_of(a), events_of(b))
                if date and date == other_date and count > 0 and count == other_count)
        return total

    def content(src):
        if content_of is not None:
            return content_of(src)
        return tuple(str(v) for k, v in record(src).items() if k not in IDENTITY_IGNORED_COLUMNS)

    dropped = set()
    order = sorted(nb, key=lambda src: (year_of(src), content(src), src))
    # A record's decision reads only the dropped state of its own links and of the SAME links between its partners.
    # It is taken again only when one of those changed since it was last taken: otherwise it would repeat itself and
    # drop nothing new.
    stale = set(order)
    changed = True
    while changed:
        changed = False
        for k in order:
            if k not in stale:
                continue
            stale.discard(k)
            partners = sorted(u for u in nb[k] if pair_key(k, u) not in dropped)
            if len(partners) < 2:
                continue
            # the partners joined through SAME links not dropped, each group in partner order and the groups in the
            # order of their first partner
            unseen = set(partners)
            group_of = {}
            for u in partners:
                if u not in unseen:
                    continue
                unseen.discard(u)
                group_of[u] = members = [u]
                for x in members:
                    for y in same_adj.get(x, set()) & unseen:
                        if pair_key(x, y) not in dropped:
                            unseen.discard(y)
                            group_of[y] = members
                            members.append(y)
            groups = defaultdict(list)
            for u in partners:
                groups[id(group_of[u])].append(u)
            groups = list(groups.values())
            conflicting = [g for x, g in enumerate(groups)
                           if any(any(two_projects(u, v) for u in g for v in h) for y, h in enumerate(groups) if y != x)]
            if not conflicting:
                continue
            cands = sorted(u for g in conflicting for u in g)
            rk = nb[k]

            def most_shared(cands):
                """The candidates sharing the most stage events with k, when that is at least one."""
                counts = [shared(k, u) for u in cands]
                best = max(counts)
                return [u for u, count in zip(cands, counts) if count == best > 0]

            narrowing = (  # each narrows the candidates it is given; an empty result keeps them
                lambda cands: [u for u in cands if rk[u].components.get("permit") == "equal"],
                lambda cands: [u for u in cands if rk[u].designator_equal],
                most_shared,
                lambda cands: [u for u in cands if rk[u].components.get("parcel") == "equal"],
                lambda cands: [u for u in cands if pair_key(k, u) in same_set],
                lambda cands: [u for u in cands if rk[u].components.get("category") == "equal"],  # rule 9: the same UNIT_CAT
            )
            for criterion in narrowing:
                hit = criterion(cands)
                if hit:
                    cands = hit
            owner = min(cands, key=lambda u: (year_of(u), u))
            owner_group = next(g for g in groups if owner in g)
            for g in conflicting:
                if g is not owner_group and any(two_projects(u, v) for u in g for v in owner_group):
                    for u in g:
                        if pair_key(k, u) not in dropped:
                            dropped.add(pair_key(k, u))
                            changed = True
                            stale.update((k, u))
                            if pair_key(k, u) in same_set:  # it no longer joins k and u as partners of a third record
                                stale.update(w for w in nb[k] if w in nb[u])

    # rule 9
    conflict = defaultdict(set)
    for (a, b), relation in relations.items():
        if relation.verdict == "TWO_UNITS" or relation.components.get("address") == "unit_ne":
            conflict[a].add(b)
            conflict[b].add(a)
    for a, b in (unrelated or ()):  # compared pairs that read UNRELATED
        conflict[a].add(b)
        conflict[b].add(a)
    canon = lambda src: (year_of(src), content(src))

    def link_rank(edge):
        relation = relations[edge]
        return (relation.components.get("permit") != "equal", not relation.designator_equal, -shared(*edge),
                relation.components.get("parcel") != "equal", sorted((canon(edge[0]), canon(edge[1]))))

    # Not `_UnionFind`: a link is refused when it would join a set to one it is forbidden from (rule 9), so the
    # union keeps each root's members and forbidden set beside the parent pointers.
    parent = {}
    group = {}
    forbidden = {}

    def root(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        group.setdefault(x, {x})
        forbidden.setdefault(x, set(conflict.get(x, ())))
        return x

    same_links = [edge for edge, relation in relations.items()
                  if relation.verdict == "SAME" and pair_key(*edge) not in dropped]
    for i, j in sorted(sorted(same_links), key=link_rank):  # ties keep the pairs' numeric order, as the reference does
        ri, rj = root(i), root(j)
        if ri == rj:
            continue
        refused = group[ri] & forbidden[rj]
        if not refused and unrelated is None:  # no compared-pair record (a stub): relate uncompared pairs on demand
            refused = any(pair_key(u, v) not in relations and two_projects(u, v) for u in group[ri] for v in group[rj])
        if refused:
            dropped.add(pair_key(i, j))
        else:
            parent[ri] = rj
            group[rj] |= group.pop(ri)
            forbidden[rj] |= forbidden.pop(ri)
    return {(a, b) for a, b in dropped} | {(b, a) for a, b in dropped}


_PLACEHOLDER_STREET_TEXT = re.compile(r"\bSEE\s+DESCRIPTION\b")


def _same_filing_copies_qualify(evidence, a, b):
    """rule 9: two SAME records of one filing count once only when they share an equal non-blank PROJECT_NAME
    (rule 10: a missing token is not a name) or both have a street address with a house number; a placeholder
    address (a house number of 9s, 5 or more digits, or the street text `SEE DESCRIPTION`) never qualifies."""
    if evidence.record_of is None:
        return True
    ra, rb = evidence.record_of(a), evidence.record_of(b)
    name = _norm_id(ra.get("PROJECT_NAME"))
    if name and name == _norm_id(rb.get("PROJECT_NAME")):
        return True
    for record in (ra, rb):
        text = _record_text(record)
        address = _parse_address(text)
        if address is None or address.numbers is None or _PLACEHOLDER_STREET_TEXT.search(text.upper()):
            return False
    return True


def resolve_cells(cells, evidence, rows):
    """Return one disposition per live P3 cell, retaining P4 and P5 stage scope.

    A record's same unit is defined by pair verdicts (P6 rules 2, 3, 5, 7 and 8): the SAME-connected cluster of its
    record (after rule 9 ownership and the rule 9 guard) plus its direct NEAR-without-evidence neighbours, applied
    cell by cell. `unit_ne` never joins (rule 3); a project row and a count-1 row are not related here (rule 9); rows
    kept as separate entries (rule 7) are not related at their stage."""
    removed = {src for src, changes in rows.row_dispositions.items()
               if any(change.action == "row_deduplicated" for change in changes)}
    preserved = {src for src, changes in rows.row_dispositions.items()
                 if any(change.rule in {"unlabeled_identical_row", "same_filing_count_differs"}
                        for change in changes)}
    separate = rows.separate
    live = cells.loc[~cells["src"].isin(removed)]
    interpreted = {(cell.src, cell.stage): cell.compared for cell in cells.itertuples(index=False)
                   if cell.compared != cell.date}
    triangle_dropped = _triangle_dropped_links(evidence.relations, live, evidence, interpreted)

    def classify(relation):
        if relation.verdict == "SAME":
            return "S"
        if (relation.verdict == "NEAR" and not relation.evidence
                and relation.components.get("address") != "unit_ne"):
            return "N"
        return None

    ordinary = {}
    for edge, relation in evidence.relations.items():
        kind = classify(relation)
        if kind and edge not in triangle_dropped:
            ordinary[edge] = kind
    actions = {}
    for stage, frame in live.groupby("stage", sort=False):
        stage_cells = {cell.src: cell for cell in frame.itertuples(index=False)}
        duplicate_of = {}
        # rule 3: one house entered twice in one filing counts its shared stage event once, whatever the triangle
        # ownership of a third record does to the pair's link.
        for (a, b), relation in sorted(evidence.relations.items()):
            if (relation.entry_rule and a in stage_cells and b in stage_cells
                    and stage_cells[a].filing_year == stage_cells[b].filing_year
                    and _cell_value(stage_cells[a]) == _cell_value(stage_cells[b])
                    and not (evidence.record_of is not None and stage_limit_applies(
                        _stage_cells(evidence.record_of(a)), _stage_cells(evidence.record_of(b))))):  # rule 7 decide a stage with different dates
                duplicate_of.setdefault(b, duplicate_of.get(a, a))

        sets = _UnionFind()

        near = defaultdict(list)
        for (a, b), kind in ordinary.items():
            if kind == "S":
                sets.union(a, b)
            else:
                near[a].append(b)
                near[b].append(a)
        members = defaultdict(list)
        for src in stage_cells:
            members[sets.find(src)].append(src)

        def related(cell, other):
            return (other is cell or not (((cell.count > 1) != (other.count > 1) and 1 in (cell.count, other.count))
                                          or (min(cell.src, other.src), max(cell.src, other.src), stage) in separate))

        context_cache = {}

        def context(src):
            if src not in context_cache:
                cell = stage_cells[src]
                cluster = [stage_cells[s] for s in members[sets.find(src)] if not stage_cells[s].undated]
                cluster = [o for o in cluster if related(cell, o)]
                nearby = [stage_cells[s] for s in near.get(src, ()) if s in stage_cells and not stage_cells[s].undated]
                nearby = [o for o in nearby if related(cell, o)]
                others = [o for o in cluster + nearby if o is not cell]
                inyear = [o for o in others if o.in_year]
                owners = sorted((o for o in inyear if o.filing_year != cell.filing_year),
                                key=lambda o: (o.filing_year, o.src))
                context_cache[src] = SimpleNamespace(cluster=cluster, near=nearby, inyear=inyear, owners=owners)
            return context_cache[src]

        def offyear_group(src):
            return [o for o in context(src).cluster if not o.in_year and not context(o.src).owners]

        def conflict_decision(src):
            """P6 rule 5 (rule 9) for a cell, or None."""
            cell = stage_cells[src]
            group = offyear_group(src)
            if cell not in group or len({_cell_value(o) for o in group}) < 2:
                return None
            chosen, note = _j1_choice(group)
            if cell is chosen:
                return CellDisposition("relocate", "conflict_all_off_year", cell.date_year, note=note)
            return CellDisposition("blank", "conflict_all_off_year", related_src=chosen.src if chosen else None)

        def blanked_by_rule5(src):
            """True when the cell's own verdict is a rule-5 blank: such a partner is outside rule 8's near group."""
            cell = stage_cells[src]
            x = context(src)
            if cell.undated or cell.in_year:
                return False
            if any(_cell_value(o) == _cell_value(cell) for o in x.owners) or x.owners:
                return False
            decision = conflict_decision(src)
            return decision is not None and decision.action == "blank"

        def near_copies(src):
            cell = stage_cells[src]
            return [o for o in context(src).near
                    if not o.in_year and _cell_value(o) == _cell_value(cell) and o.filing_year != cell.filing_year
                    and not blanked_by_rule5(o.src)]

        def decide(src):
            cell = stage_cells[src]
            x = context(src)
            if cell.undated:
                twins = [o for s in members[sets.find(src)] + list(near.get(src, ())) if s in stage_cells
                         for o in [stage_cells[s]] if o is not cell and not o.undated
                         and o.filing_year != cell.filing_year and o.count == cell.count]
                if twins:
                    twin = min(twins, key=lambda o: (not o.in_year, o.filing_year, o.src))
                    return CellDisposition("dedup", "undated", related_src=twin.src)
                return CellDisposition("keep", "undated", cell.filing_year, flags=("undated_counted_in_filing_year",))
            if cell.in_year:
                rivals = [o for o in x.inyear if o.filing_year != cell.filing_year and _cell_value(o) != _cell_value(cell)]
                # rule 9: one home's stage held in-year by filings whose dates differ in year, with the same count,
                # counts once: permit and entitlement at the earlier date, completion at the later date.
                # Different counts are not rule 9's (every row counts as filed), so they keep the old flag.
                once = [o for o in rivals if o.count == cell.count and o.date_year != cell.date_year]
                if once:
                    group = [cell, *once]
                    pick = max if stage == "completion" else min
                    kept = pick(group, key=lambda o: (o.date_year, o.src))
                    if cell is not kept:
                        return CellDisposition("blank", "s2_1_once", related_src=kept.src)
                    return CellDisposition("keep", "in_year_owner", cell.date_year, flags=("s2_1_high_likelihood",))
                several = bool(rivals)
                return CellDisposition("keep", "in_year_owner", cell.date_year,
                                       flags=("several_in_year_owners",) if several else ())
            same_owners = [o for o in x.owners if _cell_value(o) == _cell_value(cell)]
            if same_owners:
                return CellDisposition("blank", "owned_elsewhere", related_src=same_owners[0].src)
            if x.owners:
                return CellDisposition("blank", "conflict_with_in_year_owner", related_src=x.owners[0].src)
            decision = conflict_decision(src)
            if decision is not None:
                return decision
            if not cell.in_window:
                return CellDisposition("blank", "out_of_window")
            same = [o for o in offyear_group(src) if _cell_value(o) == _cell_value(cell) and o.src not in preserved
                    and (o is cell or o.filing_year != cell.filing_year or _same_filing_copies_qualify(evidence, cell.src, o.src))]
            if cell in same and len(same) >= 2:  # P6 rule 7, also within one filing (rule 9)
                survivor = min(same + near_copies(src), key=lambda o: (o.filing_year, o.src))
                if cell is survivor:
                    return CellDisposition("relocate", "stale_carrier", cell.date_year)
                return CellDisposition("blank", "stale_carrier", related_src=survivor.src)
            near_group = near_copies(src)
            if near_group:  # P6 rule 8: two off-year copies of a NEAR pair, the earliest filing's copy relocates
                survivor = min(near_group + [cell], key=lambda o: (o.filing_year, o.src))
                if cell is survivor:
                    return CellDisposition("relocate", "near_unit_copy", cell.date_year)
                return CellDisposition("blank", "near_unit_copy", related_src=survivor.src)
            return CellDisposition("relocate", "only_record", cell.date_year)

        for src in stage_cells:
            actions[src, stage] = decide(src)
        # rule 3: the later copy is blanked only when the earlier copy's cell is still counted (kept or relocated)
        for src, first in duplicate_of.items():
            earlier = actions.get((first, stage))
            if src != first and (src, stage) in actions and earlier is not None and earlier.action in ("keep", "relocate"):
                # rule 13: the cell keeps every flag the rules gave it before the merge
                actions[src, stage] = CellDisposition("blank", "duplicate_entry", related_src=first,
                                                      flags=actions[src, stage].flags)
    return actions


def apply_cell_decisions(cells, dispositions, evidence):
    """The edge cases' counted records over the cell dispositions of P6 (and again of P7: a case overrides P6 and rule 10
    for its own cells only).

    Each record of an edge case counts its entered count in the case's year (kept in its filing year or relocated to
    the year), or adds nothing (count 0). A record that holds no cell at its stage, or whose entered count is not
    the case's, raises ValueError. Returns `dispositions` with the decisions applied (the same dict, mutated)."""
    stage_counts = getattr(evidence, "stage_counts", ())
    if not stage_counts:
        return dispositions
    wanted = {(src, entry["stage"]) for entry in stage_counts for src, *_ in entry["rows"]}
    cell_at = {(cell.src, cell.stage): cell for cell in cells.itertuples(index=False) if (cell.src, cell.stage) in wanted}

    for entry in stage_counts:
        for src, counted, year, counted_on in entry["rows"]:
            key = src, entry["stage"]
            cell = cell_at.get(key)
            if cell is None:
                raise ValueError(f"stage_counts {entry['case_id']}: record {src} holds no {entry['stage']} cell")
            if not counted:  # `counted_on`: the copy of the same home that carries the count, when the case names one
                dispositions[key] = CellDisposition("blank", "stage_counts", related_src=counted_on, note=entry["case_id"])
            elif counted != cell.count:
                raise ValueError(f"stage_counts {entry['case_id']}: record {src} enters {cell.count} at {entry['stage']}, "
                                 f"settled {counted}; a running total is task 6's")
            elif cell.in_year and year == cell.filing_year:
                dispositions[key] = CellDisposition("keep", "stage_counts", year, note=entry["case_id"])
            else:
                dispositions[key] = CellDisposition("relocate", "stage_counts", year, note=entry["case_id"])
    return dispositions


@dataclass(frozen=True)
class GranularityGroup:
    stage: str
    date: str
    sources: tuple[int, ...]
    classification: str


@dataclass(frozen=True)
class GranularityResult:
    cell_dispositions: dict[tuple[int, str], CellDisposition]
    groups: tuple[GranularityGroup, ...]


def _link_house_numbers(addresses, union):
    """Connect lists at their explicit points and sweep continuous ranges without expansion."""
    lists = {}
    points = defaultdict(list)
    sweep = []
    for src, address in addresses:
        if address.number_interval is not None:
            low, high = address.number_interval
            sweep.append((low, 0, src, high))
        for number in (address.link_numbers or address.numbers):
            if len(address.link_numbers or address.numbers) > 1:
                union(src, lists.setdefault(number, src))
            points[number].append(src)
            if number.isdigit():
                sweep.append((int(number), 1, src, 0))
    for number, src in lists.items():
        for peer in points[number]:
            union(src, peer)

    # Overlapping intervals are already connected. An interval ending furthest
    # to the right represents all still-open intervals.
    right_edge, covering = -1, None
    for number, is_point, src, high in sorted(sweep):
        if number <= right_edge:
            union(src, covering)
        if not is_point and high > right_edge:
            right_edge, covering = high, src


def _granularity_components(cells, record_at, context):
    """P7 links within a single stage/date/jurisdiction/county event."""
    parents = {c.src: c.src for c in cells}

    def root(src):
        while src != parents[src]:
            parents[src] = parents[parents[src]]
            src = parents[src]
        return src

    # Not `_UnionFind`: the lower root wins.
    def union(a, b):
        a_root, b_root = root(a), root(b)
        if a_root == b_root:
            return
        parents[max(a_root, b_root)] = min(a_root, b_root)

    first = {}
    addresses = defaultdict(list)
    parcel_cells = defaultdict(list)
    project_cells = defaultdict(list)
    for cell in cells:
        src = cell.src
        record = record_at(src)
        name = _norm_id(record.get("PROJECT_NAME"))  # rule 10: a missing name never links
        keys = [("name", name)] if name else []
        projects = context.projects_of(record)
        for key in permit_key(record.get("JURS_TRACKING_ID")):
            if key in projects:
                for index, form in enumerate(key[:2]):
                    project_cells[index, form].append((src, _key_prefix(key)))
        for key in _project_name_key(record.get("PROJECT_NAME"), (), _record_text(record)):
            if key in projects:  # rule 3: a permit id inside PROJECT_NAME is a project number too
                for index, form in enumerate(key[:2]):
                    project_cells[index, form].append((src, _key_prefix(key)))
        address = _record_address(record, context)[0]  # conventions 20, 22 and 23
        if address is not None and address.name:
            street_name = address.name
            for value in (record.get("APN"), record.get("PRIOR_APN")):
                if parcel_state(value) == "ok":
                    digits = _apn_digits(_text_stripped(value))
                    # item 4(A): rule 10's parcel key tolerates the `000` suffix (the reference's rule 10 does not tolerate `0000`: with
                    # it the equal project name `SFR` joins two projects, Montclair `5477`/`5479 Palo Verde`)
                    for parcel in {digits, digits[:-3] if digits.endswith("000") else digits}:
                        parcel_cells[parcel, street_name].append((src, address.direction))
            if address.numbers is not None:
                addresses[street_name, address.suffix].append((src, address))
        for key in keys:
            union(src, first.setdefault(key, src))

    # rule 3: records holding one project number link when their letters-only prefixes are compatible (Revision 116)
    for members in project_cells.values():
        by_prefix = {}
        for src, prefix in members:
            by_prefix.setdefault(prefix, []).append(src)
        prefixes = list(by_prefix)
        for x, p in enumerate(prefixes):
            for src in by_prefix[p]:
                union(src, by_prefix[p][0])
            for q in prefixes[x + 1:]:
                if _prefix_compatible(p, q):
                    union(by_prefix[p][0], by_prefix[q][0])
    # Convention 13: a directional on one side only (`pre`) is the same street; different directionals are not.
    for members in parcel_cells.values():
        by_direction = defaultdict(list)
        for src, direction in members:
            by_direction[direction].append(src)
        undirected = by_direction.get("", [])
        for direction, sources in by_direction.items():
            for src in (*sources, *(undirected if direction else ())):
                union(src, sources[0])
    for street_cells in addresses.values():
        by_direction = defaultdict(list)
        for src, address in street_cells:
            by_direction[address.direction].append((src, address))
        for direction, directed in by_direction.items():
            group = directed + (by_direction.get("", []) if direction else [])
            if any(len(address.link_numbers or address.numbers) > 1 for _, address in group):
                _link_house_numbers(group, union)
    groups = defaultdict(list)
    for cell in cells:
        groups[root(cell.src)].append(cell)
    return groups.values()


def _tier_distribution(cells):
    distribution = defaultdict(int)
    for cell in cells:
        for field, count in cell.tiers:
            distribution[field] += count
    return dict(distribution)


def resolve_granularity(frame, cells, evidence, dispositions, *, source_positions=None):
    """Resolve rule 10 over dated P6 survivors using their original filing years.

    `frame` contains the P4-eligible records. `cells` and `dispositions` use their
    1-based source positions, which may predate filtering. The returned groups
    describe the eligible pre-reconciliation components for the independent recount.
    """
    fields = ("JURIS_NAME", "CNTY_NAME", "YEAR", "STREET_ADDRESS", "APN", "PRIOR_APN",
              "JURS_TRACKING_ID", "PROJECT_NAME", "UNIT_CAT")
    columns = {name: frame[name].to_numpy(copy=False) for name in fields if name in frame}
    offsets = None if source_positions is None else {src: i for i, src in enumerate(source_positions)}

    def record_at(src):
        offset = src - 1 if offsets is None else offsets[src]
        return {name: values[offset] for name, values in columns.items()}

    events = defaultdict(list)
    p7 = dispositions.copy()
    groups = []
    for cell in cells.itertuples(index=False):
        existing = dispositions.get((cell.src, cell.stage))
        if not cell.undated and existing is not None and existing.action in ("keep", "relocate"):
            offset = cell.src - 1 if offsets is None else offsets[cell.src]
            jurisdiction, county = (_norm_str(columns[name][offset]) for name in fields[:2])
            events[jurisdiction, county, cell.stage, cell.date].append(cell)

    def reconcile(group, stage, date):
        """rule 10 over one project and its unit rows: the filing with the largest total keeps its cells."""
        filings = defaultdict(list)
        for cell in group:
            filings[cell.filing_year].append(cell)
        if len(filings) < 2 or not any(cell.count > 1 for cell in group):
            return False
        totals = {year: sum(cell.count for cell in filed) for year, filed in filings.items()}
        mixed = any(any(c.count == 1 for c in filed) and any(c.count > 1 for c in filed)
                    for filed in filings.values())
        classification = "mixed" if mixed else "equal" if len(set(totals.values())) == 1 else "below"
        groups.append(GranularityGroup(stage, date, tuple(sorted(c.src for c in group)), classification))
        winner = min(filings, key=lambda year: (-totals[year],
                                                not any(cell.in_year for cell in filings[year]), year))
        kept = filings[winner]
        related_src = min(cell.src for cell in kept)
        unit_cells = [cell for cell in kept if cell.count == 1]
        unit_distributions = {}
        for year, filed in filings.items():
            if year == winner:
                continue
            project_cells = [cell for cell in filed if cell.count > 1]
            if project_cells and len(unit_cells) > sum(cell.count for cell in project_cells):
                unit_distributions[year] = _tier_distribution(project_cells)
            for cell in filed:
                key = cell.src, stage
                p7[key] = replace(p7[key], action="blank", rule="granularity_subset",
                                  destination_year=None, related_src=related_src)
        if unit_distributions:
            comparison = {"unit_tiers": {winner: _tier_distribution(unit_cells)},
                          "project_tiers": unit_distributions}
            comparison = "granularity_unit_sum_exceeds_project " + json.dumps(comparison, sort_keys=True)
            for cell in kept:
                key = cell.src, stage
                prior = p7[key]
                note = f"{prior.note}; {comparison}" if prior.note else comparison
                p7[key] = replace(prior, note=note, flags=(*prior.flags, "granularity_unit_sum_exceeds_project"))
        return True

    def belongs_to(unit, project):
        """rule 10: a unit row belongs to a project row of its event when its non-project permit id equals the project
        row's (rule 3 ids read from PROJECT_NAME count) or its building designator equals the project row's."""
        keys, addresses = [], []
        for src in (unit.src, project.src):
            record = record_at(src)
            projects = evidence.context.projects_of(record)
            keys.append(permit_key(record.get("JURS_TRACKING_ID"), projects)
                        + _project_name_key(record.get("PROJECT_NAME"), projects, _record_text(record)))
            addresses.append(_record_address(record, evidence.context)[0])
        if keys[0] and keys[1] and permit_relation(*keys) == "equal":
            return True
        return all(a is not None and a.designators for a in addresses) and set(addresses[0].designators) == set(addresses[1].designators)

    for (_, _, stage, date), members in events.items():
        if len({cell.filing_year for cell in members}) < 2 or not any(cell.count > 1 for cell in members):
            continue
        done = set()
        for group in _granularity_components(members, record_at, evidence.context):
            if len({cell.filing_year for cell in group}) < 2 or not any(cell.count > 1 for cell in group):
                continue
            if sum(1 for cell in group if cell.count > 1) >= 2:
                continue  # rule 10: an event holding two or more project rows is left to identity, unit rows included
            reconcile(group, stage, date)
            done.update(cell.src for cell in group)
        # rule 10's exception: in an event with two or more project rows, a unit row that belongs to exactly one project
        # row is subsumed by it as rule 10 says; project rows are never merged with each other
        project_rows = [cell for cell in members if cell.count > 1 and cell.src not in done]
        if sum(1 for cell in members if cell.count > 1) < 2:
            continue
        owned = defaultdict(list)
        for unit in (cell for cell in members if cell.count == 1 and cell.src not in done):
            owners = [project for project in project_rows if project.filing_year != unit.filing_year and belongs_to(unit, project)]
            if len(owners) == 1:
                owned[owners[0].src].append(unit)
        for project in project_rows:
            if owned.get(project.src):
                reconcile([project, *owned[project.src]], stage, date)
    return GranularityResult(p7, tuple(groups))


@dataclass(frozen=True)
class MaterializedOutput:
    cleaned: pd.DataFrame
    verification: list[dict]
    typos: list[dict]


_ZERO_ENCODING = re.compile(r"\s*(?:[+-]?0+)?\s*")


def _materialize_rows(frame, kept, blanked, relocated):
    """Copy base rows and one independent row per relocated cell, retaining the source column order.

    Consumes `frame`: each source column is deleted as soon as its output column is taken, so the
    input and the output are never both fully in memory. Nothing else may hold the columns.
    """
    dtypes = frame.dtypes
    tier_columns = stage_tier_cols(frame.columns)
    stages = {stage: [date, count, *tier_columns[prefix]] for stage, (prefix, date, count) in STAGES.items()}
    base_offsets = np.flatnonzero(kept)
    base_count = len(base_offsets)
    stage_order = {stage: pos for pos, stage in enumerate(STAGES)}
    relocated.sort(key=lambda cell: (cell[0], stage_order[cell[1]]))
    srcs, names, years = zip(*relocated) if relocated else ((), (), ())
    offsets = np.concatenate((base_offsets, np.asarray(srcs, dtype=np.int64) - 1))
    stage_names = np.asarray(names, dtype=object)
    # The cells a stage loses (blanked on a kept row, or another stage's relocated row), and the base rows whose
    # stage count is inactive once blanked: an inactive cell cannot carry tiers. Both are known before any column is
    # taken, so each output column is blanked as it is taken and never copied a second time.
    removed = {stage: np.concatenate((blanked[stage][base_offsets], stage_names != stage)) for stage in stages}
    inactive = {}
    for stage, (_, count_col, *_) in stages.items():
        count, valid = _safe_int_array(frame[count_col].iloc[base_offsets])
        inactive[stage] = np.flatnonzero(~valid | (count <= 0) | removed[stage][:base_count])
    stage_of = {column: stage for stage, columns in stages.items() for column in columns}
    tier_stage = {tier: stage for stage, (_, _, *tiers) in stages.items() for tier in tiers}
    taken = []
    for column in dtypes.index:
        series = frame[column].iloc[offsets]
        series.index = pd.RangeIndex(len(series))
        del frame[column]
        if column in stage_of:
            series = series.mask(removed[stage_of[column]])
        if column in tier_stage:
            entered = series.iloc[inactive[tier_stage[column]]]
            # Leave existing zero encodings and blanks alone. The text of each distinct value is tested once (the
            # column is never converted whole).
            codes, uniques = pd.factorize(entered)
            nonzero = np.fromiter((_ZERO_ENCODING.fullmatch(str(value)) is None for value in uniques),
                                  dtype=bool, count=len(uniques))
            stranded = np.zeros(len(series), dtype=bool)
            stranded[entered.index[codes >= 0]] = nonzero[codes[codes >= 0]]
            if stranded.any():
                series = series.mask(stranded)
        taken.append(series)
    output = pd.concat(taken, axis=1, copy=False)
    del taken

    if not relocated:
        return output

    output.loc[base_count:, "YEAR"] = pd.array(years, dtype=dtypes["YEAR"])
    for column in ("DEM_DES_UNITS", "DEM_OR_DES_UNITS", "DEM_DES_UNITS_OWN_RENT"):
        if column in dtypes:
            output.loc[base_count:, column] = pd.array(np.zeros(len(srcs), dtype=int), dtype=dtypes[column])
    return output


def materialize(frame, cells, row_rules, dispositions, *, interpretations=(), readings=(),
                invalid_sources=(), ordinary_kept=None, published=()):
    """P8 uses the complete prefilter frame and P3–P7 decisions with original 1-based source positions.

    The caller supplies ordered P2b date readings with their matching interpretation records and excluded
    P2 positions.
    An ordinary-kept mask can carry unflagged dated keeps that need no individual log record.
    Consumes `frame`: its columns are deleted while the output is built.
    """
    reference_fields = (*_LOG_IDENTITY, "YEAR", "NOTES")
    source = {name: frame[name] for name in reference_fields}
    verification = []
    typos = []
    flags = {}

    def event(src, action, rule, *, stage="", date="", count="", year=None, peer=None, note=""):
        return LogRecord(src, *(_text_raw(source[name].iat[src - 1]) for name in _LOG_IDENTITY),
                         _text_raw(source["YEAR"].iat[src - 1]), stage, date, count, action, rule, year, peer, note)

    def flag(record):
        key = record["src"], record["stage"], record["rule"]  # rule 13: every flag is kept
        existing = flags.get(key)
        if existing is None:
            flags[key] = record
        elif record.note and record.note != existing.note:
            flags[key] = existing._replace(note="; ".join(filter(None, (existing.note, record.note))))

    def typo(src, kind, *, stage="", entered="", interpreted="", reason="", **fields):
        identity = {name: _text_raw(source[name].iat[src - 1]) for name in _LOG_IDENTITY}
        identity["YEAR"] = _text_raw(source["YEAR"].iat[src - 1])
        typos.append({**identity, "kind": kind, "stage": stage, "value_as_entered": entered,
                      "interpreted_value": interpreted, "reason": reason, "source": src, **fields})

    for record, entry in zip(interpretations, readings, strict=True):
        interpreted = entry["interpreted_date"]
        flag(LogRecord(**{**record, "rule": "date_interpreted",
                          "destination_year": extract_year_from_date(interpreted)}))
        typo(record["src"], "date_interpreted", stage=record["stage"], entered=entry["date_as_entered"],
             interpreted=interpreted, reason=entry["reason"])

    for field in ("APN", "PRIOR_APN"):
        if field in frame:
            for src, value in enumerate(frame[field], 1):
                if apn_has_exponent_text(value):
                    typo(src, "apn_exponent_format", entered=value,
                         reason=f"{field} uses exponent notation. Original parcel identifier could not be recovered.")

    removed = {}
    for src, changes in row_rules.row_dispositions.items():
        for change in changes:
            if change.action == "row_deduplicated":
                removed[src] = change
            else:
                flag(event(src, change.action, change.rule, peer=change.related_src,
                           note=change.note or change.rule))
    for copy in row_rules.copy_typos:
        typo(copy.src, copy.rule, entered=copy.value_as_entered, interpreted=copy.interpreted,
             reason=copy.reason or f"{copy.field} copy of source {copy.related_src}")

    kept = ordinary_kept if ordinary_kept is not None else np.zeros(len(frame), dtype=bool)
    blanked = {stage: np.zeros(len(frame), dtype=bool) for stage in STAGES}
    relocated = []
    duplicates_logged = set()
    counts = {stage: frame[count_col] for stage, (_, _, count_col) in STAGES.items()}
    dates = {stage: frame[date_col] for stage, (_, date_col, _) in STAGES.items()}
    for src, stage, date, filing_year, undated in cells[
            ["src", "stage", "date", "filing_year", "undated"]].itertuples(index=False, name=None):
        if src not in removed:
            outcome = dispositions[src, stage]
            if outcome.action == "keep" and not (outcome.flags or undated):
                kept[src - 1] = True
                continue
        stage_count = _text_raw(counts[stage].iat[src - 1])
        entry = {"stage": stage, "date": date, "count": stage_count}
        if src in removed:
            change = removed[src]
            duplicates_logged.add(src)
            verification.append(event(src, change.action, change.rule, peer=change.related_src,
                                      note=change.note, **entry))
            continue

        if outcome.action == "keep":
            kept[src - 1] = True
        else:
            blanked[stage][src - 1] = True
            rule = outcome.rule
            note = outcome.note
            if outcome.action == "relocate":
                relocated.append((src, stage, outcome.destination_year))
                action = "stage_relocated"
            else:
                action = "stage_blanked"
                if outcome.related_src is not None:
                    discarded_notes = _text_raw(source["NOTES"].iat[src - 1])
                    if discarded_notes:
                        note = "; ".join(filter(None, (note, f"discarded_notes={discarded_notes}")))
                if outcome.rule == "undated":
                    rule = "undated_copy"
            verification.append(event(src, action, rule, year=outcome.destination_year,
                                      peer=outcome.related_src, note=note, **entry))
            if (action == "stage_blanked" and outcome.rule in {"conflict_with_in_year_owner", "conflict_all_off_year",
                                                                "stage_counts"}
                    and outcome.related_src is not None):
                # rule 9: the count that loses to the kept filing's different count is logged as entered.
                kept_count = _text_raw(counts[stage].iat[outcome.related_src - 1])
                if stage_count != kept_count:
                    typo(src, "conflicting_count", stage=stage, entered=stage_count, interpreted=kept_count,
                         reason=f"{stage} count differs from the kept count of source {outcome.related_src}")
            if action == "stage_blanked" and outcome.rule in {"s2_1_once", "stage_counts"} and outcome.related_src is not None:
                # a copy (rule 9's, or one an edge case does not count) whose date differs from the counted cell's: the
                # copy's date is logged as entered
                kept_date = _text_raw(dates[stage].iat[outcome.related_src - 1])
                if date != kept_date:
                    typo(src, "duplicate_entry_conflict", stage=stage, entered=date, interpreted=kept_date,
                         reason=f"{stage} date differs from the counted date of source {outcome.related_src}"
                                + (f"; edge case {outcome.note}" if outcome.rule == "stage_counts"
                                   else f"; {outcome.note}" if outcome.note else "; rule 9: counted once"))

        for token in outcome.flags:
            flag(event(src, "record_flagged", token, year=outcome.destination_year,
                       peer=outcome.related_src, note="; ".join((*outcome.flags, outcome.note)).rstrip("; "),
                       **entry))
        if undated:
            if outcome.rule == "undated" and outcome.action == "dedup":
                peer_year = dispositions[outcome.related_src, stage].destination_year
                if peer_year is None:
                    _, date_col, _ = STAGES[stage]
                    peer_year = extract_year_from_date(frame[date_col].iat[outcome.related_src - 1])
                interpreted = f"deduplicated against dated {peer_year} row"
            else:
                interpreted = f"counted in filing year {filing_year}"
            typo(src, "undated_positive_count", stage=stage, entered=date, interpreted=interpreted,
                 reason="Positive stage count with no readable date")

    invalid = set(invalid_sources)
    for src in np.flatnonzero(~kept) + 1:
        if src in invalid:
            has_cell = False
            for stage, (_, date_col, count_col) in STAGES.items():
                entered_count = frame[count_col].iat[src - 1]
                if (safe_int(entered_count) or 0) > 0:
                    has_cell = True
                    verification.append(event(src, "row_removed", "invalid_filing_year", stage=stage,
                                              date=_text_raw(frame[date_col].iat[src - 1]), count=_text_raw(entered_count)))
            if not has_cell:
                verification.append(event(src, "row_removed", "invalid_filing_year"))
        elif src in removed:
            if src not in duplicates_logged:
                change = removed[src]
                verification.append(event(src, change.action, change.rule,
                                          peer=change.related_src, note=change.note))
        else:
            verification.append(event(src, "row_removed", "no_counted_stage"))

    verification.extend(flags.values())
    source.clear()  # these hold views of frame columns; drop them so the columns can be freed
    counts.clear()
    dates.clear()
    count_of = {stage: frame[count_col].copy() for stage, (_, _, count_col) in STAGES.items()} if published else {}
    base_offsets = np.flatnonzero(kept)
    cleaned = _materialize_rows(frame, kept, blanked, relocated)
    # rule 12 running totals: the published count and tiers replace the entered ones on the counted row
    position = {key: len(base_offsets) + i for i, key in enumerate((src, stage) for src, stage, _ in relocated)}
    tier_columns = stage_tier_cols(cleaned.columns)
    for src, stage, count, tiers, case_id in published:
        prefix, _, count_col = STAGES[stage]
        pos = position.get((src, stage))
        if pos is None:
            if not kept[src - 1]:
                raise ValueError(f"running total {case_id}: record {src} is not in the cleaned output at {stage}")
            pos = int(np.searchsorted(base_offsets, src - 1))
        filed = _text_raw(count_of[stage].iat[src - 1])
        cleaned.at[pos, count_col] = int(count)  # the count and tier columns are whole numbers (Int64)
        for tier in tier_columns[prefix]:
            if tier in tiers:
                cleaned.at[pos, tier] = int(tiers[tier])
        verification.append(LogRecord(src, *("",) * len(_LOG_IDENTITY), "", stage, "", str(count),
                                      "stage_count_published", "running_total", None, None, f"{case_id}; filed {filed}"))
    return MaterializedOutput(cleaned, verification, typos)


def apply_stage_rules(frame, valid_years=VALID_YEARS, edge_cases=None, *, cases=None):
    """Apply P2–P8, returning the cleaned frame and (verification records, typo records).

    `edge_cases`: the edge-case file to apply (default `EDGE_CASES_PATH`). A case names its records by row content
    (`row_key`, `copy`), resolved against `frame` here; a record the frame does not hold stops the run, so a frame of a
    few records needs a file of the cases it holds. `cases`: those cases already resolved against `frame`.

    Consumes `frame`: its columns are deleted while the output is built, so the caller must not
    read it afterwards (pass `frame.copy()` to keep it).
    """
    if cases is None:
        cases = resolve_edge_cases(load_edge_cases(*([] if edge_cases is None else [edge_cases])), frame)
    columns = frame.columns
    valid_years = tuple(valid_years)
    years, known_years = _safe_int_array(frame["YEAR"])
    eligible = known_years & np.isin(years, valid_years)
    work_columns = {*_LOG_IDENTITY, "PRIOR_APN", "NOTES"}
    work_columns.update(column for _, date, count in STAGES.values() for column in (date, count))
    missing = sorted(work_columns.difference(frame.columns))
    work = frame.reindex(columns=[*frame, *missing], fill_value="") if missing else frame
    if missing:
        for column in columns:
            del frame[column]

    sources = np.flatnonzero(eligible)
    # P2b reads only the identity, YEAR and stage date/count columns of the eligible rows; the jurisdiction loop takes
    # its full rows from `work` itself, so no second copy of the frame is made. A reading of a row outside the valid
    # years is not applied: the row is dropped.
    read_columns = {*_LOG_IDENTITY, "YEAR", *(c for _, date, count in STAGES.values() for c in (date, count))}
    accepted = work if eligible.all() else pd.DataFrame(
        {c: work[c].iloc[sources] for c in work.columns if c in read_columns})
    readings = [{**reading, "src": int(np.searchsorted(sources, reading["src"] - 1)) + 1}
                for reading in date_readings(cases) if eligible[reading["src"] - 1]]
    offsets, interpretations = interpret_dates(accepted, readings)
    for record in interpretations:
        record["src"] = int(sources[record["src"] - 1]) + 1

    # Identity, duplicate and project links are scoped to a jurisdiction. Process one
    # at a time and keep only the fields P8 reads from P3 once P7 is decided.
    memberships = _per_distinct_value(accepted["JURIS_NAME"], _norm_str)
    by_jurisdiction = accepted.groupby(memberships, sort=False).indices
    cell_columns = ["src", "stage", "date", "filing_year", "undated"]
    cell_parts, row_dispositions, copy_typos, dispositions = [], {}, [], {}
    published_all = []
    ordinary_kept = np.zeros(len(work), dtype=bool)
    row_copies, applied_copies = row_copy_pairs(cases), set()
    for indices in by_jurisdiction.values():
        local = work.iloc[sources[indices]]
        positions = sources[indices] + 1
        overrides = {(i, stage): offsets[entry] for i, index in enumerate(indices)
                     for stage in STAGES if (entry := (index, stage)) in offsets}
        cells = build_cells(local, overrides, valid_years=valid_years)
        cells["src"] = positions[cells["src"].to_numpy() - 1]
        evidence = build_row_identity(local, source_positions=positions,
                                      interpreted={(i + 1, stage): date for (i, stage), date in overrides.items()})
        evidence = replace(evidence, stage_counts=edge_case_counts(cases, positions))
        published_all.extend(p for e in evidence.stage_counts for p in e.get("published", ()))
        here = set(positions.tolist())
        local_copies = [p for p in row_copies if p[0] in here and p[1] in here]
        applied_copies.update(local_copies)
        rows = resolve_rows(local, cells, evidence, source_positions=positions, row_copies=local_copies)
        p6 = apply_cell_decisions(cells, resolve_cells(cells, evidence, rows), evidence)
        p7 = resolve_granularity(local, cells, evidence, p6, source_positions=positions)
        apply_cell_decisions(cells, p7.cell_dispositions, evidence)  # an edge case also overrides rule 10, for its own cells
        row_dispositions.update(rows.row_dispositions)
        copy_typos.extend(rows.copy_typos)
        # P8 consults related dispositions for approved NOTES merges and undated twins.
        related = {(action.related_src, stage) for (_, stage), action in p7.cell_dispositions.items()
                   if action.related_src is not None}
        needs_record = np.ones(len(cells), dtype=bool)
        for index, (src, stage, undated) in enumerate(cells[["src", "stage", "undated"]].itertuples(
                index=False, name=None)):
            key = src, stage
            action = p7.cell_dispositions.get(key)
            if action is None:
                continue  # The materializer emits a record for each stage on a removed row.
            if action.action == "keep" and not (action.flags or undated):
                ordinary_kept[src - 1] = True
                needs_record[index] = False
            if needs_record[index] or key in related:
                dispositions[key] = action
        cell_parts.append(cells.loc[needs_record, cell_columns])
        del local, cells, evidence, rows, p6, p7
        # The parse caches hold one jurisdiction's addresses and permits; a record's pairs are all within its
        # jurisdiction, so clearing here keeps the hits and holds the peak to one jurisdiction's entries.
        for cached in (_parse_address_text, _token_forms, _is_missing_token, _apn_digits, parcel_state, _missing_value):
            cached.cache_clear()

    unapplied = [pair for pair in row_copies if pair not in applied_copies]
    if unapplied:  # both rows of a `row-copy` case must reach one jurisdiction's duplicate removal
        raise ValueError(f"row-copy edge case rows not compared in one jurisdiction: {unapplied}")
    del accepted, by_jurisdiction, memberships
    cells = pd.concat(cell_parts, ignore_index=True) if cell_parts else pd.DataFrame(columns=cell_columns)
    rows = RowRuleResult(row_dispositions, tuple(copy_typos))
    result = materialize(work, cells, rows, dispositions, interpretations=interpretations,
                         readings=readings, invalid_sources=np.flatnonzero(~eligible) + 1,
                         ordinary_kept=ordinary_kept, published=tuple(published_all))
    cleaned = result.cleaned.loc[:, [*columns]] if missing else result.cleaned
    return cleaned, (result.verification, result.typos)


# ---- Dictionary check: the export against HCD's Table A2 data dictionary ------------------------------
# The checks of each reporting year, built from the pinned dictionary. The script runs them on the export as
# loaded and prints the total of cells that fail (DC1, DC3); it changes no value.

DICTIONARY_PATH = _THIS_DIR / "reference" / "tablea2_data_dictionary.json"
# Diego approved these seven dictionary categories for checking. The syntax is per field, so prose and
# mixed-era lists cannot become checks through generic parsing.
_CATEGORY_SYNTAX = {
    "UNIT_CAT": "colon_key",
    "TENURE": "equals_key",
    "HISTORIC_SITES": "comma_list",
    "INFILL_UNITS": "equals_key",
    "DEM_OR_DES_UNITS": "literal_items",
    "DEM_DES_UNITS_OWN_RENT": "equals_key",
    "DENSITY_BONUS_RECEIVE_REDUCTION": "comma_list",
}
# Exact export spellings the dictionary does not list, by field; `None` means every year.
_EXPORT_CODES = {
    "INFILL_UNITS": {None: {"0"}},  # a blank form cell publishes as zero
    "DEM_DES_UNITS_OWN_RENT": {None: {"0"}},
    "HISTORIC_SITES": {frozenset(range(2018, 2025)): {"0"}},
}
_EXPORT_VOCABULARY = {"TENURE": {"Owner", "Renter"}, "DEM_DES_UNITS_OWN_RENT": {"Owner", "Renter"}}
# A category checked against the row's other cell: the `DEM_DES_UNITS` of a `DEM_OR_DES_UNITS` answer (DC3 D2).
_CONTEXT_COLUMN = {"DEM_OR_DES_UNITS": "DEM_DES_UNITS"}
_YES_NO = re.compile(r"\s*(y|yes|n|no)(?:$|[\s.,;:!?)\-–—])", re.IGNORECASE)
# HCD's dictionary misspells these column names (AT1); the export spells them as the key says.
_DICTIONARY_NAMES = {"EXTREMELY_INCOME_NDR": "EXTREMELY_LOW_INCOME_NDR",
                     "BP_EXTREMELY_INCOME_NDR": "BP_EXTREMELY_LOW_INCOME_NDR",
                     "CO_EXTREMELY_INCOME_NDR": "CO_EXTREMELY_LOW_INCOME_NDR",
                     "JURS_TRACKINIG_ID": "JURS_TRACKING_ID"}


def _dictionary_words(text):
    """The letters and digits of `text` in any script, lower-cased, split at everything else."""
    return tuple(re.findall(r"[^\W_]+", text.casefold()))


def _yes_no(text):
    """`y` or `n` for a Yes/No answer (`Y`, `Yes`, `N`, `No` in any case, then nothing, punctuation or an explanation
    with no digit: a number there is a misplaced value, not an explanation), otherwise None (AT1)."""
    match = _YES_NO.match(text)
    if match is None or any(char.isdigit() for char in text[match.end():]):
        return None
    return match.group(1).casefold()[0]


def _dictionary_listed(field, syntax):
    values = set()
    for item in field.get("valid_values", []):
        if syntax == "colon_key":
            values.add(item.split(":", 1)[0].strip())
        elif syntax == "equals_key":
            values.add(item.split("=", 1)[0].strip())
        elif syntax == "comma_list":
            values.update(value.strip() for value in item.split(",") if value.strip())
        elif syntax == "literal_items":
            values.add(item.strip())
        else:
            raise ValueError(f"unsupported category syntax: {syntax}")
    return values


def _dictionary_absent(text):
    """A blank cell or a missing-information token (N/A, NA, None, NULL: `_is_missing_token`) passes every check."""
    return not text.strip() or _is_missing_token(text)


def _calendar_date(value):
    for pattern, fmt in ((r"[0-9]{4}-[0-9]{2}-[0-9]{2}", "%Y-%m-%d"),
                         (r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", "%Y-%m-%d %H:%M:%S"),
                         (r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}", "%m/%d/%Y")):
        if re.fullmatch(pattern, value):
            try:
                datetime.strptime(value, fmt)
                return True
            except ValueError:
                pass
    return False


def _score_bounds(entry):
    ranges = [match for value in entry.get("valid_values", [])
              if (match := re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*", value))]
    if len(ranges) != 1:
        raise ValueError("SCORE dictionary must declare exactly one numeric range")
    lower, upper = map(float, ranges[0].groups())
    return lower, upper


# ASCII digits only: float() and `\d` also accept other scripts' digits, which the dictionary's types do not.
_ASCII_FLOAT = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
# The same with thousands separators (`1,000`), for the dictionary's Int and Float types (DC1).
_WHOLE = r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)"
_ASCII_INTEGER = rf"[+-]?{_WHOLE}"
_ASCII_DECIMAL = rf"[+-]?(?:{_WHOLE}(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"


def _in_range(value, lower, upper):
    return re.fullmatch(_ASCII_FLOAT, value) is not None and lower <= float(value) <= upper


def _category_test(allowed):
    """The test of a category: the text is an allowed value in its own letters (case aside), or equal to one ignoring
    case, spaces, hyphens and punctuation, or a whole-word prefix of one (`Development Standards`), when its first
    word contains a letter (so `2` is not `2 to 4` nor `5` `5+`); in a Yes/No category it may also be `Y`, `N`,
    `Yes` or `No` in any case, followed by punctuation or an explanation without a digit (`No, state mins`)
    (DC3 D1, AT1)."""
    forms = [_dictionary_words(value) for value in allowed]
    literal = {value.strip().casefold() for value in allowed}
    yes_no = any("".join(form) in ("y", "n", "yes", "no") for form in forms)

    def test(value, text):
        words = _dictionary_words(text)
        if text.strip().casefold() in literal:
            return True
        if not words:
            return False
        prefix = any(char.isalpha() for char in words[0]) and any(words == form[:len(words)] for form in forms)
        return prefix or (yes_no and _yes_no(text) is not None)
    return test


def _units_test(allowed):
    """The test of `DEM_OR_DES_UNITS`, which reads the answer with its row's `DEM_DES_UNITS` (DC3 D2): `No` or `0`
    with 0 units is a blank answer, `Yes` with units above 0 is an answer, `Demolition` is `Demolished`; a `Yes` with
    0 units or a `No` with units above 0 contradicts the row. The value is the pair (answer, units)."""
    category = _category_test(allowed)

    def test(pair, text):
        answer, units = pair
        words = _dictionary_words(text)
        if words == ("demolition",):
            return True
        answered = _yes_no(text)
        if words == ("0",) or answered == "n":
            return units is not None and int(units) == 0
        if answered:
            return units is not None and int(units) > 0
        return category(answer, text)
    return test


def _dictionary_checks(entry, name):
    """The checks of one field, as (check name, value test, export codes by year): a type check for an Int, Float or
    Date field, the SCORE range, and an approved category list. A test takes one stored value and its text (`str` of
    the value, as the export or the loader holds it); a missing cell passes every check. `DENSITY_BONUS_INCENTIVES`
    has none: its list ends in `Other`, so every description is an incentive (DC3 D3)."""
    checks = []
    if entry["type"] in ("Int", "Init"):
        checks.append(("dictionary integer",
                       lambda value, text: re.fullmatch(_ASCII_INTEGER, text.strip()) is not None, None))
    elif entry["type"] == "Float":
        checks.append(("dictionary float",
                       lambda value, text: re.fullmatch(_ASCII_DECIMAL, text.strip()) is not None, None))
    elif entry["type"] == "Date":
        checks.append(("dictionary calendar date", lambda value, text: _calendar_date(text.strip()), None))
    if name == "SCORE":
        lower, upper = _score_bounds(entry)
        checks.append((f"dictionary range {lower:g}-{upper:g}",
                       lambda value, text: _in_range(text.strip(), lower, upper), None))
    if name in _CATEGORY_SYNTAX:
        allowed = _dictionary_listed(entry, _CATEGORY_SYNTAX[name]) | _EXPORT_VOCABULARY.get(name, set())
        test = _units_test(allowed) if name in _CONTEXT_COLUMN else _category_test(allowed)
        checks.append(("dictionary category", test, _EXPORT_CODES.get(name)))
    return checks


def _export_codes(codes_by_years, year):
    return set().union(*(values for years, values in (codes_by_years or {}).items() if years is None or year in years))


def _with_context(codes, values, context):
    """`codes` and `values` of a column recoded over the distinct (value, `context` value) pairs, so that each pair
    is tested once. A missing cell keeps code -1; a missing context value is `None`."""
    context_codes, context_uniques = pd.factorize(context, use_na_sentinel=True)
    width = len(context_uniques) + 1
    key = np.where(codes >= 0, codes * width + context_codes + 1, -1)
    present = key >= 0
    pairs, inverse = np.unique(key[present], return_inverse=True)
    recoded = np.full(len(codes), -1)
    recoded[present] = inverse
    return recoded, [(values[k // width], None if k % width == 0 else context_uniques[k % width - 1]) for k in pairs]


def check_dictionary(frame, which, dictionary_path=DICTIONARY_PATH):
    """The cells of `frame` that do not conform to HCD's data dictionary, as rows (the dictionary's four misspelled
    column names are read as the export's, `_DICTIONARY_NAMES`): one per reporting year, column and check, with action
    `dictionary_violation_<which>`, the rule `<column>: <check>`, the rows and the cells. Rows whose YEAR is not a whole
    number have no year's rules to check against; they are reported together as one `YEAR: dictionary reporting year`
    row with a blank year. Each checked column is factorized once; each check tests each distinct value once and maps
    the result back to the cells through the codes."""
    dictionary = json.loads(Path(dictionary_path).read_bytes())
    fields = {_DICTIONARY_NAMES.get(entry["name"], entry["name"]): entry for entry in dictionary["fields"]}
    governed = sorted(set(fields) & set(frame.columns) - {"YEAR"})
    text = frame["YEAR"].astype("string").str.strip()
    whole = text.str.fullmatch(r"[0-9]+").fillna(False).to_numpy(dtype=bool)
    rows = []
    if (~whole).any():
        rows.append({"action": f"dictionary_violation_{which}", "rule": "YEAR: dictionary reporting year", "year": "",
                     "stage": "", "records": int((~whole).sum()), "cells": int((~whole).sum()), "units": ""})
    year_of = pd.Series(pd.NA, index=frame.index, dtype="Int64")
    year_of[whole] = text[whole].astype("Int64")
    years = sorted(int(y) for y in year_of.dropna().unique())
    positions = {year: np.flatnonzero(year_of.eq(year).fillna(False).to_numpy(dtype=bool)) for year in years}
    labels = frame.index.to_numpy()
    found = []
    for name in governed:
        checks = _dictionary_checks(fields[name], name)
        if not checks:
            continue
        codes, uniques = pd.factorize(frame[name], use_na_sentinel=True)  # missing cells get -1 and pass
        values = list(uniques)
        if name in _CONTEXT_COLUMN:
            codes, values = _with_context(codes, values, frame[_CONTEXT_COLUMN[name]])
        texts = [str(value[0] if name in _CONTEXT_COLUMN else value) for value in values]
        absent = np.array([_dictionary_absent(t) for t in texts], dtype=bool)
        for check, test, codes_by_years in checks:
            passed = absent | np.array([test(v, t) for v, t in zip(values, texts)], dtype=bool)
            for year in years:
                extra = _export_codes(codes_by_years, year)
                ok = passed | np.array([v in extra for v in values], dtype=bool) if extra else passed
                failing = positions[year][~np.append(ok, True)[codes[positions[year]]]]
                if failing.size:
                    found.append((year, name, check, int(pd.unique(labels[failing]).size), int(failing.size)))
    for year, name, check, records, cells in sorted(found):
        rows.append({"action": f"dictionary_violation_{which}", "rule": f"{name}: {check}", "year": str(year),
                     "stage": "", "records": records, "cells": cells, "units": ""})
    return rows


def _write_records(path, columns, records):
    with path.open("w", encoding="utf-8", newline="") as stream:
        if records and isinstance(records[0], LogRecord):
            writer = csv.writer(stream)
            writer.writerow(columns)
        else:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
        writer.writerows(records)


def _readback_count(path, metric, expected):
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream)
        next(rows, None)
        count = sum(1 for _ in rows)
    if count != expected:
        raise ValueError(f"{metric}: {path} has {count} records after writing, expected {expected}")
    print(f"{metric}={count}")
    return count


def write_prefilter(frame, path):
    """Write the P1 frame with the 1-based source position used by the verification log."""
    dump = frame.copy(deep=False)
    dump.insert(0, "src", np.arange(1, len(frame) + 1))
    dump.to_csv(path, index=False, lineterminator="\r\n")


def write_outputs(result, output_dir, *, verify_log=None, edge_cases=None, record_column="record",
                  record_lines=None):
    """P9 writes the deliverables, `edge_decision_matrix.csv` from the edge cases (DS1), and an optional scratch
    verification log."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cleaned_path = output_dir / "tablea2_cleaned_parsefilter_repair.csv"
    result.cleaned.to_csv(cleaned_path, index=False, lineterminator="\r\n")
    counts = {"rows_written_cleaned": _readback_count(cleaned_path, "rows_written_cleaned", len(result.cleaned))}
    outputs = [(output_dir / "possible_typos.csv", TYPO_COLUMNS, result.typos, "possible_typos_written")]
    if edge_cases is not None:
        rows = list(edge_matrix_rows(edge_cases, record_column, record_lines))
        columns = tuple(record_column if name == "record" else name for name in EDGE_MATRIX_COLUMNS)
        outputs.append((output_dir / "edge_decision_matrix.csv", columns, rows, "edge_matrix_records"))
    if verify_log is not None:
        outputs.append((Path(verify_log), VERIFICATION_COLUMNS, result.verification, "verify_log_records"))
    for path, columns, records, metric in outputs:
        _write_records(path, columns, records)
        counts[metric] = _readback_count(path, metric, len(records))
    return counts


def main(*, verify_log=None, dump_prefilter=None, edge_cases=None):
    path = apr_path
    print(f"Loading: {path}")
    df = load_records(path)
    check_export_header(df.columns)
    rows_loaded_main_pipeline = len(df)
    int64_columns_loaded = [c for c in df.columns if df[c].dtype == "Int64"]
    if dump_prefilter is not None:
        write_prefilter(df, dump_prefilter)
    dictionary_violations = sum(int(r["cells"]) for r in check_dictionary(df, "input"))
    cases = resolve_edge_cases(load_edge_cases(*([] if edge_cases is None else [edge_cases])), df)
    df_clean, (verification, typos) = apply_stage_rules(
        df, VALID_YEARS, cases=cases)
    del df
    output = MaterializedOutput(df_clean, verification, typos)
    write_outputs(output, _output_dir, verify_log=verify_log, edge_cases=cases, record_column=record_header(path),
                  record_lines=record_start_lines(path, [r["src"] for case in cases for r in case["records"]]))

    metrics = [
        ("rows_loaded_main_pipeline", rows_loaded_main_pipeline),
        ("int64_columns_loaded", len(int64_columns_loaded)),
        ("rows_dropped_invalid_year", len({r.src for r in verification if r.rule == "invalid_filing_year"})),
        ("dedup_rows_removed", len({r.src for r in verification if r.action == "row_deduplicated"})),
        ("dictionary_violations", dictionary_violations),
    ]
    _print_summary_block(metrics)
    print("int64_columns_loaded_list " + ",".join(int64_columns_loaded))
    print(f"Output cleaned data: {cleaned_path}")


def run_repair(base_dir: Path, output_dir: Path | None = None, input_path: Path | None = None,
               *, verify_log=None, dump_prefilter=None, edge_cases=None) -> None:
    _set_paths(base_dir, output_dir, input_path)
    try:
        _output_dir.mkdir(parents=True, exist_ok=True)
        with open(apr_path, "rb"):
            pass
    except OSError as exc:
        raise RuntimeError(f"cannot read input {apr_path} or create output directory {_output_dir}: {exc}") from exc
    main(verify_log=verify_log, dump_prefilter=dump_prefilter, edge_cases=edge_cases)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Clean the HCD APR Table A2 export: check its structure, count each stage in its year, remove duplicates.")
    parser.add_argument("--input", type=Path, default=None, help="APR export CSV (default: <repo>/tablea2.csv)")
    parser.add_argument("--output", type=Path, default=_REPO_ROOT,
                        help="directory for the cleaned CSV, possible typos and edge decision matrix")
    parser.add_argument("--verify-log", type=Path, help="write the per-change verification CSV")
    parser.add_argument("--dump-prefilter", type=Path, help="write the P1 frame with source row positions")
    parser.add_argument("--edge-cases", type=Path, help="use a different edge-case file")
    args = parser.parse_args()
    run_repair(_REPO_ROOT, args.output, args.input, verify_log=args.verify_log, dump_prefilter=args.dump_prefilter,
               edge_cases=args.edge_cases)
