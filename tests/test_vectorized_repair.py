"""Phase 1: the streaming repair, pass A, the segment load and the vectorized downstream stages.

The reference is today's module (HEAD 90c1930) copied verbatim to tests/reference/. Its `_THIS_DIR` reads
template_spec.json beside the module, so it is executed with `__file__` set to the live module's path;
the copy itself is untouched.
"""
import contextlib
import csv
import hashlib
import importlib.util
import io
import itertools
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from hypothesis import example, given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_repair_swallow_dedup as base  # noqa: E402  (its row/stream builders; reads only the header)

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "data-cleanup/tablea2_parsefilter_repair.py"
REFERENCE = REPO / "tests/reference/repair_90c1930.py"
OLD_EXPORT_PATH = REPO / "tablea2_old_52col.csv"
OLD_EXPORT_SHA256 = "1ecb5cf1a2318999acc741742e240bed7345b925908fe5dd554882003afe0c27"


def load_reference():
    module = types.ModuleType("reference_cleaner")
    module.__file__ = str(SOURCE)  # so `_THIS_DIR` finds template_spec.json; the copy is not edited
    exec(compile(REFERENCE.read_text(encoding="utf-8"), str(REFERENCE), "exec"), module.__dict__)
    return module


cleaner = base.cleaner
reference = load_reference()

BS = chr(92)
QQ = chr(34)
OPENER = "," + QQ + BS * 2 + QQ * 2          # ,"\\""
HOST = BS * 2 + QQ * 2                         # \\""
CLOSER = "ABC" + QQ * 3 + ",rest"              # JURIS followed by three quotes


def stream_text(text):
    """`_repair_stream` of `text`: (repaired text, counts..., truncated rows, fired), via temp files."""
    with tempfile.TemporaryDirectory() as directory:
        raw, out = Path(directory) / "raw.csv", Path(directory) / "out.csv"
        raw.write_text(text, encoding="utf-8", newline="")
        result = cleaner._repair_stream(raw, out)
        fired = result[-1]
        assert out.exists() == fired, "the repaired file exists exactly when a rule fired"
        return (out.read_text(encoding="utf-8", newline="") if fired else universal_newlines(text), *result)


def universal_newlines(text):
    """The text as `Path.read_text` returns it: CRLF and a bare CR become a newline."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def reference_text(text):
    with contextlib.redirect_stdout(io.StringIO()):
        fixed, n_open, n_close, closer_lines, host, opener_lines = reference._repair_quote_corruption(
            universal_newlines(text))
    return fixed, n_open, n_close, closer_lines, host, opener_lines, reference._extract_truncated_closer_rows(
        fixed, closer_lines)


class StreamRepairTests(unittest.TestCase):
    """The stream equals the reference on small texts, which cover what the old export lacks."""

    @settings(max_examples=30, deadline=None, derandomize=True)
    @given(
        trigger=st.sampled_from(("opener", "host", "closer")),
        left=st.text(alphabet="abcXYZ012 _-", min_size=0, max_size=8),
        right=st.text(alphabet="abcXYZ012_-", min_size=0, max_size=8),
        ending=st.sampled_from(("\n", "\r\n")),
    )
    @example(trigger="opener", left="", right="", ending="\n")
    @example(trigger="host", left="", right="", ending="\n")
    @example(trigger="closer", left="", right="", ending="\n")
    def test_generated_triggers_match_reference_without_growing_lines(self, trigger, left, right, ending):
        """Failure caught: a repair diverges from the established trigger behavior or grows a source line; Diego publishes the cleaned CSV."""
        header = "c0,c1,c2" + ending
        if trigger == "opener":
            text = header + left + OPENER + right + ",z" + ending
        elif trigger == "host":
            text = header + left + HOST + "," + right + ending + "ABC" + QQ * 3 + ",rest" + ending
        else:
            text = header + "ABC" + QQ * 3 + "," + right + ending
        fixed, n_open, n_close, closers, host, openers, truncated, fired = stream_text(text)
        self.assertTrue(fired)  # Positive control: generated texts contain an active repair trigger.
        source_lines = universal_newlines(text).splitlines()
        output_lines = fixed.splitlines()
        self.assertEqual(len(output_lines), len(source_lines))
        self.assertTrue(all(len(after) <= len(before) for before, after in zip(source_lines, output_lines)))
        want = reference_text(text)
        self.assertEqual((fixed, n_open, n_close, closers, host, openers), want[:6])
        pd.testing.assert_frame_equal(pd.DataFrame(truncated), want[6])

    def test_no_trigger_reads_raw(self):
        """§10.1 failure caught: the asserted behavior “no trigger reads raw” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case.

With nothing to repair `fired` is False and the pipeline loads the raw file, leaving no repaired file."""
        text = base.to_text([base.valid_layout_row(APN="A")])
        loaded = []
        real_load = cleaner._load_repaired_records

        def spy(path, opener_lines):
            loaded.append((Path(path), sorted(p.name for p in Path(path).parent.iterdir())))
            return real_load(path, opener_lines)

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            root = Path(directory)
            (root / "tablea2.csv").write_text(text, encoding="utf-8", newline="")
            stack.enter_context(patch.object(cleaner, "_load_repaired_records", side_effect=spy))
            with contextlib.redirect_stdout(io.StringIO()):
                cleaner.run_repair(root, root)
            self.assertEqual(loaded[0][0], (root / "tablea2.csv").resolve())
            self.assertNotIn("repaired.csv", loaded[0][1])

    def test_other_separator_stops_with_a_report(self):
        """§10.1 failure caught: the asserted behavior “other separator stops with a report” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / "raw.csv"
            raw.write_text(f"c0,c1\nA{OPENER}x\x0by\n", encoding="utf-8", newline="")
            with self.assertRaisesRegex(ValueError, "separator other than newline"):
                cleaner._repair_stream(raw, Path(directory) / "out.csv")


class OldExportRepairTests(unittest.TestCase):
    """A missing file fails in setUpClass; it is never skipped."""

    @classmethod
    def setUpClass(cls):
        cls.digest = hashlib.sha256(OLD_EXPORT_PATH.read_bytes()).hexdigest()

    def test_input_is_the_pinned_old_export(self):
        """§10.1 failure caught: the asserted behavior “input is the pinned old export” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        self.assertEqual(self.digest, OLD_EXPORT_SHA256)

    def test_repaired_file_identical(self):
        """§10.1 failure caught: the asserted behavior “repaired file identical” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        raw = OLD_EXPORT_PATH.read_text(encoding="utf-8", errors="replace")
        with contextlib.redirect_stdout(io.StringIO()):
            ref_text, *ref_rest = reference._repair_quote_corruption(raw)
        ref_truncated = reference._extract_truncated_closer_rows(ref_text, ref_rest[2])
        ref_hash = hashlib.sha256(ref_text.encode("utf-8")).hexdigest()
        del raw, ref_text
        self.assertTrue(ref_hash.startswith("22f9fbaf") and ref_hash.endswith("3814"), ref_hash)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "repaired.csv"
            n_open, n_close, closers, host, openers, truncated, fired = cleaner._repair_stream(OLD_EXPORT_PATH, out)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), ref_hash)
        self.assertTrue(fired)
        self.assertEqual((n_open, n_close, host), (135, 89, 72))
        self.assertEqual([closers, host, openers], [ref_rest[2], ref_rest[3], ref_rest[4]])
        self.assertEqual(len(truncated), 89)
        pd.testing.assert_frame_equal(pd.DataFrame(truncated), ref_truncated)


def write_csv(directory, text, name="in.csv"):
    path = Path(directory) / name
    path.write_text(text, encoding="utf-8", newline="")
    return path


class RecordMapTests(unittest.TestCase):
    def test_record_map_matches_reader(self):
        """§10.1 failure caught: the asserted behavior “record map matches reader” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        wide = ",".join(["w"] * 7)
        text = ("a,b,c,d\n"
                "1,2,3,4\n"
                "\n"                                   # blank line: not a record
                '"multi\nline",2,3,4\n'                # one record over two physical lines
                "5,6\n"                                # short
                f"{wide}\n"                            # over-wide
                '7,"x\r\ny",9,10\r\n'                  # CRLF inside a quoted field and as terminator
                "11,12,13,14")                         # no final newline
        with tempfile.TemporaryDirectory() as directory:
            path = write_csv(directory, text)
            starts, ends, widths, overwide, cr_records = cleaner._record_map(path, 4)
            with open(path, encoding="utf-8", newline="") as fh:
                reader = csv.reader(fh)
                next(reader)
                previous, want = reader.line_num, []
                for fields in reader:
                    if fields:
                        want.append((previous + 1, reader.line_num, len(fields)))
                    previous = reader.line_num
            counted = cleaner._count_csv_rows(path)
        self.assertEqual(list(zip(starts.tolist(), ends.tolist(), widths.tolist())), want)
        self.assertEqual(overwide, [(7, wide.split(","))])
        self.assertEqual(want[1], (4, 5, 4))                      # the multi-line record spans lines 4-5
        self.assertEqual(counted, 4)


class CarriageReturnAndNulTests(unittest.TestCase):
    """What today's `read_text` did to a CR, and what pandas would do to a NUL, decided before pandas reads."""

    def cleaned_both(self, text):
        """Decoded cleaned fields from the live pipeline and reference for the same input."""
        results = []
        for module in (cleaner, reference):
            with tempfile.TemporaryDirectory() as directory:
                root, out = Path(directory) / "in", Path(directory) / "out"
                root.mkdir()
                out.mkdir()
                (root / "tablea2.csv").write_bytes(text.encode("utf-8"))
                with contextlib.redirect_stdout(io.StringIO()):
                    module.run_repair(root, out)
                with (out / "tablea2_cleaned_parsefilter_repair.csv").open(newline="", encoding="utf-8") as f:
                    results.append(list(csv.DictReader(f)))
        return results

    def text_with_notes(self, notes, terminator):
        active = dict(BP_ISSUE_DT1="2023-05-04", NO_BUILDING_PERMITS="1", BP_ABOVE_MOD_INCOME="1")
        rows = [base.valid_layout_row(APN="A1", NOTES=notes, **active),
                base.valid_layout_row(APN="A2", NOTES="plain", **active)]
        buffer = io.StringIO()
        csv.writer(buffer, lineterminator=terminator).writerows([base.HEADER, *rows])
        return buffer.getvalue()

    def test_cr_inside_a_quoted_field_is_translated_like_read_text(self):
        """§10.1 failure caught: the asserted behavior “cr inside a quoted field is translated like read text” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        for name, notes, terminator in (("crlf in field, crlf file", "line1\r\nline2", "\r\n"),
                                        ("crlf in field, lf file", "line1\r\nline2", "\n"),
                                        ("bare cr in field", "line1\rline2", "\n")):
            with self.subTest(name):
                live, ref = self.cleaned_both(self.text_with_notes(notes, terminator))
                self.assertEqual(live, ref)
                self.assertEqual([row["NOTES"] for row in live], ["line1\nline2", "plain"])

    def test_cr_records_are_counted_by_pass_a(self):
        """§10.1 failure caught: the asserted behavior “cr records are counted by pass a” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        with tempfile.TemporaryDirectory() as directory:
            plain = write_csv(directory, "a,b\r\n1,2\r\n3,4\r\n", "plain.csv")
            inside = write_csv(directory, 'a,b\r\n"x\r\ny",2\r\n3,4\r\n', "inside.csv")
            lf_file = write_csv(directory, 'a,b\n"x\r\ny",2\n3,4\n', "lf.csv")
            self.assertEqual([cleaner._record_map(p, 2)[4] for p in (plain, inside, lf_file)], [0, 1, 1])

    def test_nul_byte_stops_with_its_line(self):
        """§10.1 failure caught: the asserted behavior “nul byte stops with its line” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        with tempfile.TemporaryDirectory() as directory:
            path = write_csv(directory, "a,b\n1,2\n3,x\x00y\n5,6\n")
            with self.assertRaisesRegex(ValueError, "line 3 .* NUL"):
                cleaner._record_map(path, 2)
            rows = base.to_text([base.valid_layout_row(APN="A1", NOTES="a\x00b")])
            root = Path(directory) / "root"
            root.mkdir()
            (root / "tablea2.csv").write_text(rows, encoding="utf-8", newline="")
            with self.assertRaisesRegex(ValueError, "line 2 .* NUL"), contextlib.redirect_stdout(io.StringIO()):
                cleaner.run_repair(root, root)


class OverwideFirstRecordTests(unittest.TestCase):
    def test_first_record_overwide_not_index(self):
        """§10.1 failure caught: the asserted behavior “first record overwide not index” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case.

A first data record one field too wide must not make pandas read its extra field as an index."""
        base_cells = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner")
        first = base.row(APN="FIRST", **base_cells) + ["NULL"]
        second = base.row(APN="SECOND", **base_cells)
        third = base.row(APN="THIRD", **base_cells) + ["X"]
        df, rejects, reconstructed, counts = base.load_path(base.to_text([first, second, third]))
        self.assertEqual(list(df["APN"]), ["FIRST", "SECOND"])
        self.assertEqual(df.shape[1], base.W)
        self.assertEqual((counts["overwide_rows_trimmed"], counts["overwide_rows_unrepaired"]), (1, 1))
        self.assertEqual([r["source_line"] for r in rejects], [4])
        self.assertEqual([r["source_line"] for r in reconstructed], [2])


class SegmentEquivalenceTests(unittest.TestCase):
    """The reference's whole-list result equals the segment path's, stream by stream."""

    def assert_equivalent(self, text, repair=True):
        fixed, openers = text, set()
        if repair:
            fixed, _, _, _, _, opener_lines, _, _ = stream_text(text)
            openers = set(opener_lines)
        ref_df, ref_rej, ref_rec, ref_counts = reference._load_repaired_records(fixed, set(openers))
        df, rej, rec, counts = base.load_path(fixed, openers)
        self.assertEqual(df.shape, ref_df.shape)
        pd.testing.assert_frame_equal(base.as_text(df), base.as_text(ref_df))
        pd.testing.assert_frame_equal(df.isna(), ref_df.isna())
        self.assertEqual([c for c in df.columns if str(df[c].dtype) == "Int64"],
                         [c for c in ref_df.columns if str(ref_df[c].dtype) == "Int64"])
        self.assertEqual((rej, rec, counts), (ref_rej, ref_rec, ref_counts))
        self.assertEqual(df.attrs["opener_quote_kept_rows"], ref_df.attrs["opener_quote_kept_rows"])
        return counts, df.attrs["opener_quote_kept_rows"]

    BASE = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner")

    def plain(self, n):
        return base.valid_layout_row(APN=f"P{n}", NOTES="n")

    def opener_stream(self):
        opener = r'"\\""'
        text = "\n".join([base.HEADER_LINE, ",".join(self.plain(0)),
                          base.raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NO_FA_DR=opener),
                          base.raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", PRIOR_APN=opener),
                          ",".join(self.plain(1))]) + "\n"
        return text

    def overwide_rows(self):
        return [base.row(APN='016709102"""', **self.BASE) + ["NULL"], base.row(APN="P2", **self.BASE) + ["X"]]

    def split_rows(self):
        parent = ["TOWN", "San Diego", "2018", "", "P", "A", "GENESIS"] + ["NULL"] * 45
        cont1 = ["MIL", "T9", "2 to 4", "Owner"] + ["0"] * 7 + ["", "0"] + ["0"] * 7 + ["2018-03-27", "3"] + \
                ["NULL"] * 30                                        # lead 22
        cont2 = ["LENIA\"", "x", "y"] + ["0"] * 22 + ["NULL"] * 27  # lead 25: 7 + 21 + 24 == 52
        self.assertEqual((len(cont1), len(cont2)), (52, 52))
        return [parent, cont1, cont2]

    def fold_rows(self):
        parent = base.row(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NOTES="first part")
        return [parent, ["second", "mid"] + ["NULL"] * 50, ["third", 'end"'] + ["NULL"] * 50]

    def guard_rows(self):
        parent = base.row(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NOTES="first part")
        return [parent, ["OTHERJ"], ["second", 'part"'] + ["NULL"] * 50]

    def memo_rows(self):
        return [base.SonomaMemoTests().memo_row()]

    def shifted_text(self):
        return base.HEADER_LINE + "\n" + "\n".join(base.raw_file_line(n) for n in (357383, 136226, 623464)) + "\n"

    def text_split_rows(self):
        return [base.TextSplitTests().split_row()]

    def test_1_opener_in_prior_apn_and_no_fa_dr(self):
        """§10.1 failure caught: the asserted behavior “1 opener in prior apn and no fa dr” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, kept = self.assert_equivalent(self.opener_stream())
        self.assertEqual((counts["opener_quote_cells_kept"], counts["opener_quote_cells_emptied"]), (1, 1))
        self.assertEqual(kept, [1])

    def test_2_overwide_null_excess_and_other_excess(self):
        """§10.1 failure caught: the asserted behavior “2 overwide null excess and other excess” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.overwide_rows(), self.plain(1)]))
        self.assertEqual((counts["overwide_rows_trimmed"], counts["overwide_rows_unrepaired"]), (1, 1))

    def test_3_split_with_two_continuations(self):
        """§10.1 failure caught: the asserted behavior “3 split with two continuations” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.split_rows(), self.plain(1)]))
        self.assertEqual((counts["split_records_rejoined"], counts["split_continuation_rows"]), (1, 2))

    def test_4_fold_chain_with_terminator_quote(self):
        """§10.1 failure caught: the asserted behavior “4 fold chain with terminator quote” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.fold_rows(), self.plain(1)]))
        self.assertEqual((counts["notes_continuation_rows"], counts["fold_terminator_quotes_stripped"]), (2, 1))

    def test_5_guard_blocked_fold(self):
        """§10.1 failure caught: the asserted behavior “5 guard blocked fold” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.guard_rows(), self.plain(1)]))
        self.assertEqual((counts["continuation_rows_unresolved"], counts["notes_continuation_rows"]), (1, 0))

    def test_6_sonoma_memo(self):
        """§10.1 failure caught: the asserted behavior “6 sonoma memo” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.memo_rows(), self.plain(1)]))
        self.assertEqual(counts["sonoma_memo_rows_realigned"], 1)

    def test_7_merge_merge_next_unmerge(self):
        """§10.1 failure caught: the asserted behavior “7 merge merge next unmerge” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(self.shifted_text(), repair=False)
        self.assertEqual([counts[f"shifted_rows_realigned_{k}"] for k in ("merge", "merge_next", "unmerge")], [1, 1, 1])

    def test_8_text_split(self):
        """§10.1 failure caught: the asserted behavior “8 text split” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        counts, _ = self.assert_equivalent(base.to_text([self.plain(0), *self.text_split_rows(), self.plain(1)]))
        self.assertEqual(counts["shifted_rows_realigned_merge_text"], 1)
        text = base.HEADER_LINE + "\n" + base.raw_file_line(4658) + "\n" + base.raw_file_line(121889) + "\n"
        self.assert_equivalent(text, repair=False)

    def test_9_all_mixed_with_a_single_non_candidate_between_segments(self):
        """§10.1 failure caught: the asserted behavior “9 all mixed with a single non candidate between segments” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        shifted = self.shifted_text().split("\n")[1:-1]
        body = [",".join(r) for r in (self.plain(0), self.plain(1))]
        body += [shifted[0]]
        body += [",".join(self.plain(2))]                                   # exactly one non-candidate
        body += [",".join(r) for r in self.memo_rows()]
        body += [",".join(self.plain(3))]
        text = base.HEADER_LINE + "\n" + "\n".join(body) + "\n" + base.to_text(
            [*self.overwide_rows(), self.plain(4), *self.split_rows(), self.plain(5), *self.fold_rows(),
             self.plain(6), *self.guard_rows(), self.plain(7), *self.text_split_rows(), self.plain(8)]
        ).split("\n", 1)[1]
        text = self.opener_stream() + text.split("\n", 1)[1]
        counts, kept = self.assert_equivalent(text)
        for key in ("opener_quote_cells_kept", "overwide_rows_trimmed", "split_records_rejoined",
                    "notes_continuation_rows", "continuation_rows_unresolved", "sonoma_memo_rows_realigned",
                    "shifted_rows_realigned_merge", "shifted_rows_realigned_merge_text"):
            self.assertGreaterEqual(counts[key], 1, key)
        self.assertEqual(len(kept), 1)


class DatePhaseStatusTests(unittest.TestCase):
    """`_date_phase_status` equals the reference's per-row `_row_date_phase_status`, on every dtype the
    frame can hold (Int64 and pyarrow text as loaded, object after a degrade)."""

    YEARS = ["2023", "2022", "", "abc", "2023.0", "-5", None]
    COUNTS = ["1", "0", "-3", "", "x", "1.0", "07", None]
    DATES = ["2023-04-05", "2022-12-31 10:11:12", "4/5/2023", "12/31/2022", "2023", "not a date", "", None,
             "2023-4-5", "20230405", "1/2/20233"]

    def cases(self):
        rows = []
        for year, c1, c2, d1, d2 in itertools.product(self.YEARS[:6] + [None], self.COUNTS, ["1", None],
                                                      self.DATES, self.DATES[:6]):
            rows.append({"YEAR": year, "NO_BUILDING_PERMITS": c1, "BP_ISSUE_DT1": d1,
                         "NO_ENTITLEMENTS": c2, "ENT_APPROVE_DT1": d2,
                         "NO_OTHER_FORMS_OF_READINESS": c1, "CO_ISSUE_DT1": d1})
        return rows

    def check(self, frame):
        mismatch, match, label = cleaner._date_phase_status(frame)
        for i, record in enumerate(frame.astype(object).to_dict("records")):
            want = reference._row_date_phase_status(record)
            self.assertEqual((bool(mismatch[i]), bool(match[i]), label[i] or None), want, record)

    def test_object_columns(self):
        """§10.1 failure caught: the asserted behavior “object columns” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        rows = self.cases()
        self.assertGreater(len(rows), 1000)
        self.check(pd.DataFrame(rows, dtype=object))

    def test_loaded_dtypes(self):
        """§10.1 failure caught: the asserted behavior “loaded dtypes” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        rows = [r for r in self.cases() if r["YEAR"] in ("2023", "2022", None)
                and all(r[c] in ("1", "0", None) for c in ("NO_BUILDING_PERMITS", "NO_ENTITLEMENTS"))]
        frame = pd.DataFrame(rows, dtype="string[pyarrow]")
        for col in ("YEAR", "NO_BUILDING_PERMITS", "NO_ENTITLEMENTS", "NO_OTHER_FORMS_OF_READINESS"):
            frame[col] = pd.to_numeric(frame[col]).astype("Int64")
        self.assertGreater(len(frame), 100)
        self.check(frame)

    def test_cases_exercise_each_outcome(self):
        """§10.1 failure caught: the asserted behavior “cases exercise each outcome” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case.

Positive control: the reference returns every outcome on the cases, so equality is not vacuous."""
        outcomes = {reference._row_date_phase_status(r)[:2] for r in self.cases()}
        self.assertEqual(outcomes, {(False, False), (True, False), (False, True), (True, True)})


class IdentityIndexTests(unittest.TestCase):
    def test_matches_reference(self):
        """§10.1 failure caught: the asserted behavior “matches reference” regresses; Diego, who publishes cleaned APR exports, could receive an incorrect result for that case."""
        cols = [*cleaner.IDENTITY_KEY_COLS, "UNIT_CAT", "TENURE"]
        rows = [["Town", "County", "2024", "P1", "1 Main St", "ID1", "ADU", "Renter"],
                ["TOWN ", "county", "2024", "P1", "1 main st", "ID1", "ADU", "Renter"],
                ["Town", "County", "2024", "N/A", "2 Main St", "none", "SFD", "Owner"],
                ["Town", "County", "2024", "", "2 Main St", "", "SFD", "Owner"],
                ["Town", "County", "2023", "P1", "1 Main St", "ID1", "ADU", "Renter"],
                [None, "County", "2024", None, None, None, None, None]]
        frame = pd.DataFrame(rows, columns=cols, dtype="string[pyarrow]")
        frame["YEAR"] = pd.to_numeric(frame["YEAR"]).astype("Int64")
        ref_frame = frame.astype(object).where(frame.notna(), np.nan)
        new_index, ref_index = cleaner._build_identity_index(frame), reference._build_identity_index(ref_frame)
        for identity in [dict(zip(cols, r)) for r in rows] + [dict(zip(cols, ["Town"] * 8))]:
            self.assertEqual(cleaner._identity_matches(new_index, identity),
                             reference._identity_matches(ref_index, identity), identity)
        self.assertEqual(sorted(len(v) for v in new_index.values()), sorted(len(v) for v in ref_index.values()))
        self.assertTrue(any(len(v) > 1 for v in new_index.values()))


if __name__ == "__main__":
    unittest.main()
