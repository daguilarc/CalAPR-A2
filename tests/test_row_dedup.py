"""Row deduplication, the loader's literal tokens and the year range, on the current 69-column export's header.

Moved from `test_repair_swallow_dedup.py` (removed with the old-export repairs, 2026-12-05) with their assertions
unchanged; the header is now `tablea2.csv`'s (gitignored, at the repo root; a missing file fails the module).
"""
import contextlib
import csv
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "data-cleanup/tablea2_parsefilter_repair.py"
NO_EDGE_CASES = REPO / "tests/fixtures/no_edge_cases.json"
spec = importlib.util.spec_from_file_location("row_dedup_cleaner", SOURCE)
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)

with open(REPO / "tablea2.csv", encoding="utf-8", newline="") as _fh:
    HEADER = next(csv.reader(_fh))


def row(**over):
    """A row of the export's header; unspecified fields are ''."""
    unknown = set(over) - set(HEADER)
    assert not unknown, unknown
    return [over.get(c, "") for c in HEADER]


def valid_layout_row(**over):
    return row(**{**dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner"), **over})


def frame_of(rows, header=HEADER):
    return pd.DataFrame(rows, columns=header)


def to_text(rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return buf.getvalue()


def load(text):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "export.csv"
        path.write_text(text, encoding="utf-8", newline="")
        return cleaner.load_records(path)


def cell(df, i, col):
    """A cell as text, '' for a missing value."""
    v = df[col].iloc[i]
    return "" if pd.isna(v) else str(v)


class DedupCoercionTests(unittest.TestCase):
    def test_output_values_preserved(self):
        active = dict(BP_ISSUE_DT1="2023-03-04", NO_BUILDING_PERMITS="1", BP_ABOVE_MOD_INCOME="1")
        rows = [
            valid_layout_row(APN="A", DEM_DES_UNITS="N", NO_ENTITLEMENTS="", **active),
            valid_layout_row(APN="B", DEM_DES_UNITS="2", **active),
        ]
        out, (verification, _) = cleaner.apply_stage_rules(frame_of(rows), edge_cases=NO_EDGE_CASES)
        self.assertEqual(verification, [])
        self.assertEqual(list(out["DEM_DES_UNITS"]), ["N", "2"])
        self.assertEqual(out["NO_ENTITLEMENTS"].iloc[0], "")


class DedupKeyTests(unittest.TestCase):
    BASE = dict(JURIS_NAME="T", CNTY_NAME="Alameda", YEAR="2023", APN="A", STREET_ADDRESS="1 X", PROJECT_NAME="P",
                JURS_TRACKING_ID="T1", UNIT_CAT="SFD", TENURE="Owner", CO_ISSUE_DT1="2023-01-01",
                NO_OTHER_FORMS_OF_READINESS="1", CO_ABOVE_MOD_INCOME="1")

    def pair(self, a, b):
        return frame_of([row(**{**self.BASE, **a}), row(**{**self.BASE, **b})])

    def test_pairs_reported(self):
        out, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {"CO_ISSUE_DT1": "2023-02-02"}), edge_cases=NO_EDGE_CASES)
        self.assertEqual(list(out["CO_ISSUE_DT1"]), ["2023-01-01"])
        self.assertEqual([(r["src"], r["related_src"], r["stage_date"], r["stage_count"])
                          for r in changes if r["action"] == "row_deduplicated"], [(2, 1, "2023-02-02", "1")])

    def test_pairs_name_their_kind(self):
        _, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {"CO_ISSUE_DT1": "2023-02-02"}), edge_cases=NO_EDGE_CASES)
        self.assertEqual([r["rule"] for r in changes], ["same_filing_one_date"])

    def test_blank_id_removal_listed(self):
        out, (changes, typos) = cleaner.apply_stage_rules(self.pair({"JURS_TRACKING_ID": ""}, {}), edge_cases=NO_EDGE_CASES)
        self.assertEqual(list(out["JURS_TRACKING_ID"]), ["T1"])
        self.assertEqual([(r["rule"], r["JURS_TRACKING_ID"], r["related_src"]) for r in changes],
                         [("blank_id_copy", "", 2)])
        self.assertEqual([(r["kind"], r["value_as_entered"], r["source"]) for r in typos],
                         [("blank_id_copy", "", 1)])

    def test_missing_values_shown_blank_not_nul(self):
        missing = {"APN": pd.NA, "PROJECT_NAME": pd.NA}
        out, (changes, typos) = cleaner.apply_stage_rules(self.pair(missing, missing), edge_cases=NO_EDGE_CASES)
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            log = root / "verify.csv"
            cleaner.write_outputs(cleaner.MaterializedOutput(out, changes, typos), root / "out", verify_log=log)
            raw = log.read_text(encoding="utf-8")
            with log.open(encoding="utf-8", newline="") as stream:
                (record,) = csv.DictReader(stream)
        self.assertEqual((record["APN"], record["PROJECT_NAME"]), ("", ""))
        self.assertNotIn(chr(0), raw)

    def test_identical_pair_not_reported(self):
        """The replacement audit records an identical pair explicitly."""
        out, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {}), edge_cases=NO_EDGE_CASES)
        self.assertEqual(len(out), 1)
        self.assertEqual([(r["action"], r["rule"], r["src"], r["related_src"]) for r in changes],
                         [("row_deduplicated", "identical_row", 2, 1)])


class MalformedApnCopyDedupTests(unittest.TestCase):
    """A `row-copy` edge case removes one row as a copy of another that differs only in the named field. The synthetic
    case is written here from the synthetic frame's own row keys, never read from the shipped `edge_cases.json`."""

    BAD_APN = "22197"
    GOOD_APN = "460-410-004"

    def wide_row(self, **over):
        values = dict(JURIS_NAME="HEMET", CNTY_NAME="Riverside", YEAR="2025", APN=self.BAD_APN,
                      PRIOR_APN=self.BAD_APN, STREET_ADDRESS="5343 AMARYLLIS ST.", PROJECT_NAME="B2404-095",
                      JURS_TRACKING_ID="SFR", UNIT_CAT="SFD", TENURE="Owner",
                      NO_BUILDING_PERMITS="1", BP_ISSUE_DT1="2025-04-02", BP_ABOVE_MOD_INCOME="1")
        values.update(over)
        return [values.get(column, "") for column in HEADER]

    def pair(self, bad=None, good=None):
        malformed = {"PRIOR_APN": self.BAD_APN, **(bad or {})}
        canonical = {"APN": self.GOOD_APN, "PRIOR_APN": self.GOOD_APN, **(good or {})}
        return frame_of([self.wide_row(**malformed), self.wide_row(**canonical)])

    def case_file(self, frame, records=None, category="row-copy"):
        keys = cleaner.row_keys(frame)
        records = records or [{"row_key": keys[0], "copy": 1, "role": "removed", "field": "APN", "apn": self.BAD_APN},
                              {"row_key": keys[1], "copy": 1, "role": "kept", "field": "APN", "apn": self.GOOD_APN}]
        case = {"id": "T1", "old_ids": [], "category": category, "decision": "synthetic copy", "evidence": "synthetic",
                "url": [], "records": records}
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        self.addCleanup(Path(handle.name).unlink)
        json.dump({"edge_cases": [case]}, handle)
        handle.close()
        return handle.name

    def test_row_copy_case_drops_only_the_removed_row(self):
        """Failure caught: Diego can publish the same permit twice when the copy a row-copy case names is not collapsed; the reviewer loses the literal values if the removal is unreported."""
        frame = self.pair()
        path = self.case_file(frame)
        result, (changes, typos) = cleaner.apply_stage_rules(frame.copy(), edge_cases=path)
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0][["APN", "PRIOR_APN"]].tolist(), [self.GOOD_APN, self.GOOD_APN])
        self.assertEqual([(r["rule"], r["APN"], r["related_src"]) for r in changes],
                         [("malformed_apn_copy", self.BAD_APN, 2)])
        self.assertEqual([(r["kind"], r["value_as_entered"]) for r in typos],
                         [("malformed_apn_copy", self.BAD_APN)])

    def test_without_the_case_nothing_is_removed(self):
        """Failure caught: the script removes a row on its own reading of the values; only a reviewed edge case may."""
        result, (changes, typos) = cleaner.apply_stage_rules(self.pair(), edge_cases=NO_EDGE_CASES)
        self.assertEqual(list(result["APN"]), [self.BAD_APN, self.GOOD_APN])
        self.assertNotIn("malformed_apn_copy", [r["rule"] for r in changes])
        self.assertNotIn("malformed_apn_copy", [r["kind"] for r in typos])

    def test_row_copy_case_counts_nothing(self):
        """Failure caught: a row-copy case treated as a counting case blocks duplicate removal or sets stage counts."""
        frame = self.pair()
        cases = cleaner.resolve_edge_cases(cleaner.load_edge_cases(self.case_file(frame)), frame)
        self.assertEqual(cleaner.edge_case_counts(cases, [1, 2]), ())
        self.assertEqual(cleaner.row_copy_pairs(cases), [(1, 2, "APN")])
        rows = list(cleaner.edge_matrix_rows(cases, "Row #", {1: 2, 2: 3}))
        self.assertEqual([(r["category"], r["apn"], r["stage"], r["count"], r["note"]) for r in rows],
                         [("row-copy", self.BAD_APN, "", "", "removed as a copy of the kept row"),
                          ("row-copy", self.GOOD_APN, "", "", "kept; the removed row copies it")])

    def test_unresolvable_or_malformed_case_stops_the_run(self):
        """Failure caught: a case whose rows the export lacks, or that does not name one removed and one kept row, is skipped silently."""
        frame = self.pair()
        keys = cleaner.row_keys(frame)
        absent = [{"row_key": "0" * 64, "copy": 1, "role": "removed", "field": "APN"},
                  {"row_key": keys[1], "copy": 1, "role": "kept", "field": "APN"}]
        with self.assertRaises(ValueError):
            cleaner.apply_stage_rules(frame.copy(), edge_cases=self.case_file(frame, absent))
        for label, records in (("one record", absent[1:]),
                               ("two removed", [{**absent[1], "role": "removed"}, {**absent[1], "role": "removed"}]),
                               ("a count", [{**r, "count": 1} for r in absent])):
            with self.subTest(label=label), self.assertRaises(ValueError):
                cleaner.load_edge_cases(self.case_file(frame, records))
        one_row = [{"row_key": keys[1], "copy": 1, "role": "removed", "field": "APN"},
                   {"row_key": keys[1], "copy": 1, "role": "kept", "field": "APN"}]
        with self.assertRaises(ValueError):
            cleaner.apply_stage_rules(frame.copy(), edge_cases=self.case_file(frame, one_row))


class LiteralTokenTests(unittest.TestCase):
    """Text loads without default NA parsing: only blank (and the export's NULL marker) is missing."""

    def test_na_like_tokens_survive(self):
        r = valid_layout_row(APN="N/A", PROJECT_NAME="N/A", STREET_ADDRESS="n/a", JURS_TRACKING_ID="NA",
                             NOTES="None", FIN_ASSIST_NAME="null", DR_TYPE="NULL")
        df = load(to_text([r]))
        self.assertEqual([cell(df, 0, c) for c in ("APN", "PROJECT_NAME", "STREET_ADDRESS", "JURS_TRACKING_ID",
                                                    "NOTES", "FIN_ASSIST_NAME")],
                         ["N/A", "N/A", "n/a", "NA", "None", "null"])
        self.assertTrue(pd.isna(df["DR_TYPE"].iloc[0]))
        self.assertTrue(pd.isna(df["PRIOR_APN"].iloc[0]))

    def test_whole_number_column_with_token_stays_text(self):
        rows = [valid_layout_row(APN="a", NO_ENTITLEMENTS="N/A", NO_BUILDING_PERMITS="3"),
                valid_layout_row(APN="b", NO_ENTITLEMENTS="2", NO_BUILDING_PERMITS="4")]
        df = load(to_text(rows))
        self.assertEqual([cell(df, i, "NO_ENTITLEMENTS") for i in (0, 1)], ["N/A", "2"])
        self.assertTrue(pd.api.types.is_string_dtype(df["NO_ENTITLEMENTS"]) or df["NO_ENTITLEMENTS"].dtype == object)
        self.assertEqual(str(df["NO_BUILDING_PERMITS"].dtype), "Int64")


class VocabularyTests(unittest.TestCase):
    def test_years_match_maps(self):
        sys.path.insert(0, str(REPO))
        try:
            from maps import build_maps
        finally:
            sys.path.remove(str(REPO))
        self.assertEqual(build_maps.YEARS, (min(cleaner.VALID_YEARS), max(cleaner.VALID_YEARS)))



class GeocoderColumnsTests(unittest.TestCase):
    """R-1: "identical" ignores HCD's geocoder columns. Failure caught: two records that differ only in LATITUDE,
    LONGITUDE, STD_ADDRESS or SCORE order differently in the triangle step, so which link drops (and which row
    survives) depends on the geocoder's output."""

    def test_the_row_text_that_orders_records_leaves_out_the_geocoder_columns(self):
        base = dict(JURIS_NAME="TOWN", CNTY_NAME="Kern", YEAR="2024", STREET_ADDRESS="12 MAIN ST",
                    UNIT_CAT="SFD", NO_BUILDING_PERMITS="1", BP_ISSUE_DT1="2024-04-02")
        rows = [[{**base, "LATITUDE": lat, "SCORE": score}.get(c, "") for c in HEADER]
                for lat, score in (("35.1", "100"), ("36.9", "80"))]
        evidence = cleaner.build_row_identity(frame_of(rows), source_positions=[1, 2])
        first, second = evidence.content_of(1), evidence.content_of(2)
        self.assertEqual(first, second)
        self.assertEqual(len(first), len(HEADER) - len(cleaner.IDENTITY_IGNORED_COLUMNS))


class ExportHeaderTests(unittest.TestCase):
    """Failure caught: an export with a changed layout is cleaned anyway, and the rulings that read a missing column
    (it reads as blank) or compare whole rows (they compare other columns) change without a word."""

    def test_the_export_header_passes(self):
        cleaner.check_export_header(HEADER)

    def test_a_changed_layout_stops_naming_what_changed(self):
        cases = {
            "missing": ([c for c in HEADER if c != "SCORE"], "missing ['SCORE']"),
            "extra": ([*HEADER, "NEW_FIELD"], "extra ['NEW_FIELD']"),
            "reordered": ([HEADER[1], HEADER[0], *HEADER[2:]], f"column 1 is {HEADER[1]}"),
        }
        for label, (header, message) in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(cleaner.InputStructureError) as raised:
                    cleaner.check_export_header(header)
                self.assertIn(message, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
