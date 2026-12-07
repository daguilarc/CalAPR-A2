"""The edge-case check (H) judges the rows the cleaning script loads, and only from the log of this input.
Failures caught: (1) a blank line in the export shifts the checker's row numbers off the script's, so it judges the wrong
records; (2) a verification log from another export is judged against this export's rows."""
import csv
import importlib.util
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_edge_cases", REPO / "tools/check_edge_cases.py")
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)
cleaner = checker.cleaner

HEADER = [*cleaner._LOG_IDENTITY, "YEAR", "ENT_APPROVE_DT1", "NO_ENTITLEMENTS", "BP_ISSUE_DT1", "NO_BUILDING_PERMITS",
          "CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS"]


def record(name, year="2020", entitlements="1"):
    ident = {"JURIS_NAME": name, "CNTY_NAME": "Kern", "STREET_ADDRESS": f"{name} ST", "APN": "1", "JURS_TRACKING_ID": "",
             "PROJECT_NAME": "", "UNIT_CAT": "SFD", "TENURE": "Owner"}
    return {**ident, "YEAR": year, "ENT_APPROVE_DT1": "2020-01-01", "NO_ENTITLEMENTS": entitlements,
            "BP_ISSUE_DT1": "", "NO_BUILDING_PERMITS": "", "CO_ISSUE_DT1": "", "NO_OTHER_FORMS_OF_READINESS": ""}


def write(directory, name, rows, blank_after=None):
    path = Path(directory) / name
    lines = [",".join(HEADER)]
    for i, r in enumerate(rows, 1):
        lines.append(",".join(r[c] for c in HEADER))
        if i == blank_after:
            lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_log(directory, source_rows, action="stage_blanked", rule="", note=""):
    path = Path(directory) / "log.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, cleaner.VERIFICATION_COLUMNS)
        w.writeheader()
        for src, r in source_rows:
            w.writerow({"src": src, **{c: r[c] for c in cleaner._LOG_IDENTITY}, "filing_year": r["YEAR"],
                        "stage": "entitlement", "action": action, "rule": rule, "note": note})
    return path


class CheckEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.a, self.b, self.c = record("A", entitlements="1"), record("B", entitlements="2"), record("C", entitlements="3")

    def judged(self, input_path, log_path, wanted, *, readings=False):
        frame = cleaner.load_records(input_path)
        out, totals, flagged = checker.published(log_path, checker.input_rows(frame, wanted), wanted)
        return (out, totals, flagged) if readings else (out, totals)

    def test_a_blank_line_does_not_shift_the_rows_judged(self):
        path = write(self.dir.name, "in.csv", [self.a, self.b, self.c], blank_after=1)
        log = write_log(self.dir.name, [(1, self.a)])
        out, _ = self.judged(path, log, {3})
        self.assertEqual(out, {(3, "entitlement"): (3, "2020")})

    def test_a_date_reading_is_found_by_its_flag_in_the_log(self):
        """A `date-reading` case holds when the log flags its row and stage with the reading (its note)."""
        path = write(self.dir.name, "in.csv", [self.a, self.b])
        note = "date_interpreted: 2820-01-01 -> 2020-01-01: reason"
        log = write_log(self.dir.name, [(2, self.b)], action="record_flagged", rule="date_interpreted", note=note)
        _, _, flagged = self.judged(path, log, {1, 2}, readings=True)
        self.assertEqual(flagged, {(2, "entitlement"): note})

    def test_a_log_from_another_input_stops_naming_the_row_and_field(self):
        log = write_log(self.dir.name, [(1, self.a), (2, self.b)])
        same = write(self.dir.name, "same.csv", [self.a, self.b, self.c])
        self.judged(same, log, {1, 2})
        swapped = write(self.dir.name, "swapped.csv", [self.b, self.a, self.c])
        with self.assertRaisesRegex(checker.LogMismatch, "row 1.*JURIS_NAME"):
            self.judged(swapped, log, {1, 2})


if __name__ == "__main__":
    unittest.main()
