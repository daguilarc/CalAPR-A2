"""Edge cases are keyed by row content (RK1; `openspec/changes/2026-12-07-content-keyed-edge-cases/`, task 1).

Reader: whoever reruns the cleaning on a new HCD export, which may order the same rows differently. An edge case names
a record by its row key (`row_key`: the SHA-256 of the row's cells outside the four geocoder columns) and its copy
number among the rows with that key, so the order of the export decides nothing.

Tests (a)-(c) of the spec's task 1, over the whole-row records of `tests/fixtures/f2b_records.json` and the shipped
`edge_cases.json`. Test (d), the run on the 2026-11-19 export byte-identical to the G baseline apart from the matrix's
record columns, with H and UN1, is `tools/run_g.sh` (a run of minutes on a file this suite does not own).
"""
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from runpy import run_path

REPO = Path(__file__).resolve().parents[1]
helpers = run_path(str(Path(__file__).with_name("test_f2b_stage_rules.py")))
engine, frame_of, CASES, SHIPPED, NO_EDGE_CASES = (
    helpers[name] for name in ("engine", "frame_of", "CASES", "SHIPPED", "NO_EDGE_CASES"))


def write_cases(cases):
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"edge_cases": cases}, handle)
    handle.close()
    return handle.name


def cases_in(frame):
    """The shipped edge cases' records that are rows of `frame`, by row key and copy, as a case file's content."""
    keys = engine.row_keys(frame)
    copies = {key: keys.count(key) for key in set(keys)}
    return [{**case, "records": here} for case in SHIPPED
            if (here := [r for r in case["records"] if r["copy"] <= copies.get(r["row_key"], 0)])]


def clean(frame, cases):
    path = write_cases(cases)
    try:
        cleaned, _ = engine.apply_stage_rules(frame.copy(), edge_cases=path)
    finally:
        os.unlink(path)
    return sorted(tuple(str(v) for v in row) for row in cleaned.itertuples(index=False))


# The engine's own duplicate rules choose a survivor by position in two-row Artesia (`duplicate_entry` blanks the later
# row's completion), so its output changes with the order even with no edge case (measured 2026-12-07: shuffling
# `artesia` changes the cleaned rows with the shipped edge cases and with none); no edge-case change can make it hold.
ORDER_DEPENDENT_WITHOUT_EDGE_CASES = {"artesia"}


class ShuffleTests(unittest.TestCase):
    def test_a_shuffling_the_rows_changes_no_cleaned_output(self):
        """(a) On a small export, shuffling the rows changes no cleaned output and no edge-case decision (an edge case's
        decision shows in the cleaned rows: the counts it sets and the CASE_ID it stamps). Non-vacuous: at least one
        case's edge cases change its cleaned output against the run with none."""
        acted = 0
        for name in sorted(set(CASES) - ORDER_DEPENDENT_WITHOUT_EDGE_CASES):
            frame = frame_of(name)[1]
            cases = cases_in(frame)
            if not cases:
                continue
            reference = clean(frame, cases)
            acted += reference != clean(frame, [])
            for seed in (1, 2):
                order = list(range(len(frame)))
                random.Random(seed).shuffle(order)
                shuffled = frame.iloc[order].reset_index(drop=True)
                self.assertEqual(clean(shuffled, cases), reference, f"{name}, shuffle {seed}")
        self.assertGreater(acted, 0)


class UnresolvedKeyTests(unittest.TestCase):
    @staticmethod
    def one_case(record):
        return [{"id": "9999", "category": "high-likelihood", "decision": "test",
                 "records": [{"stage": "permit", "count": 1, "year": 2020, **record}]}]

    def setUp(self):
        self.frame = frame_of("anaheim_sabina")[1]
        self.key = engine.row_keys(self.frame)[0]

    def test_resolvable_key_runs(self):
        """Control for (b) and (c): the same file with a key the export holds, copy 1, runs."""
        clean(self.frame, self.one_case({"row_key": self.key, "copy": 1}))

    def test_b_a_key_absent_from_the_export_stops_the_run_naming_the_case(self):
        with self.assertRaisesRegex(ValueError, "edge case 9999"):
            clean(self.frame, self.one_case({"row_key": "0" * 64, "copy": 1}))

    def test_c_a_copy_beyond_the_export_stops_the_run_naming_the_case(self):
        copies = engine.row_keys(self.frame).count(self.key)
        with self.assertRaisesRegex(ValueError, "edge case 9999"):
            clean(self.frame, self.one_case({"row_key": self.key, "copy": copies + 1}))


class MatrixHeaderTests(unittest.TestCase):
    """MX1: the matrix's record column holds the line in the export CSV where the record starts, as a text editor numbers
    it (line 1 is the header), in the export the run read, headed with that export's date when the input is the export
    `export.json` names, and with the input's file name otherwise."""

    def test_header_carries_the_date_only_for_the_named_export(self):
        import csv
        import hashlib
        import contextlib
        import io

        frame = frame_of("anaheim_sabina")[1]
        cases = engine.resolve_edge_cases(cases_in(frame), frame)
        self.assertTrue(cases)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            export = root / "tablea2.csv"
            export.write_text("a,b\n1,2\n", encoding="utf-8")
            named = root / "export.json"
            named.write_text(json.dumps({"date": "2026-12-05", "sha256": hashlib.sha256(export.read_bytes()).hexdigest()}))
            other = root / "other.csv"
            other.write_text("a,b\n1,3\n", encoding="utf-8")
            saved, engine.EXPORT_PATH = engine.EXPORT_PATH, named
            try:
                self.assertEqual(engine.record_header(export), "Row # (Dec 5 Export)")
                self.assertEqual(engine.record_header(other), "Row # (other.csv)")
            finally:
                engine.EXPORT_PATH = saved
            for header in ("Row # (Dec 5 Export)", "Row # (other.csv)"):
                out = root / ("out_" + header[7:-1].replace(" ", "_"))
                engine.write_outputs(engine.MaterializedOutput(frame.iloc[:0], [], []), out, edge_cases=cases,
                                     record_column=header,
                                     record_lines={r["src"]: 1000 + r["src"] for c in cases for r in c["records"]})
                with (out / "edge_decision_matrix.csv").open(newline="", encoding="utf-8") as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(list(rows[0]), [header if c == "record" else c for c in engine.EDGE_MATRIX_COLUMNS])
                self.assertEqual([int(r[header]) for r in rows],
                                 [1000 + r["src"] for c in cases for r in c["records"]])


class MatrixLineTests(unittest.TestCase):
    """MX1: the record column is the line a text editor shows, not the record's position among data rows."""

    def matrix_lines(self, text, srcs):
        import csv
        with tempfile.TemporaryDirectory() as directory:
            export = Path(directory) / "x.csv"
            export.write_bytes(text.encode("utf-8"))
            cases = [{"id": "1", "decision": "d", "records": [
                {"src": s, "stage": "permit", "count": 1, "year": 2020} for s in srcs]}]
            lines = engine.record_start_lines(export, srcs)
            engine.write_outputs(engine.MaterializedOutput(pd_empty(), [], []), Path(directory) / "out",
                                 edge_cases=cases, record_column="Row #", record_lines=lines)
            with (Path(directory) / "out" / "edge_decision_matrix.csv").open(newline="", encoding="utf-8") as f:
                return [int(r["Row #"]) for r in csv.DictReader(f)]

    def test_record_after_multiline_field_and_blank_line_is_the_editor_line(self):
        # line 1 header; 2 "a"; 3-5 record 2 (field spans lines 3-5); 6 blank; 7 record 3; 8 record 4
        text = 'h1,h2\n1,a\n2,"x\ny\nz"\n\n3,c\n4,d\n'
        self.assertEqual(self.matrix_lines(text, [1, 2, 3, 4]), [2, 3, 7, 8])

    def test_first_data_record_is_line_2(self):
        self.assertEqual(self.matrix_lines("h1,h2\n1,a\n", [1]), [2])


def pd_empty():
    return frame_of("anaheim_sabina")[1].iloc[:0]


if __name__ == "__main__":
    unittest.main()
