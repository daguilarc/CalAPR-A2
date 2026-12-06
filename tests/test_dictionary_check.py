"""The dictionary check the cleaning script runs (V). Failure caught: a value that breaks HCD's own data dictionary
passes unreported, or a valid value is reported, and Diego publishes a cleaned CSV without knowing what in it
breaks the dictionary. Moved from `test_form_schema_p2.py` (2026-12-05) with the same cases."""
import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dictionary_check_cleaner", REPO / "data-cleanup/tablea2_parsefilter_repair.py")
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)


class DictionaryCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def check(self, columns, rows, dictionary_path=cleaner.DICTIONARY_PATH):
        """{(year, column, check): cells} for the rows, loaded as the script loads an export."""
        path = self.root / "export.csv"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            writer.writerows(rows)
        found = cleaner.check_dictionary(cleaner.load_records(path), "input", dictionary_path)
        return {(int(r["year"] or 0), *r["rule"].split(": ", 1)): r["cells"] for r in found}

    def altered_dictionary(self, name, values):
        dictionary = json.loads(cleaner.DICTIONARY_PATH.read_text(encoding="utf-8"))
        next(field for field in dictionary["fields"] if field["name"] == name)["valid_values"] = values
        path = self.root / f"dictionary-{name}.json"
        path.write_text(json.dumps(dictionary), encoding="utf-8")
        return path

    def test_all_years_and_empty_typed_cells_pass(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "ENT_APPROVE_DT1", "SCORE"]
        self.assertEqual(self.check(columns, [[str(y), "SFD", "O", "", "", ""] for y in range(2018, 2026)]), {})

    def test_invalid_numeric_token_fails(self):
        found = self.check(["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR"], [["2018", "SFD", "O", "12x"]])
        self.assertEqual(found, {(2018, "ACUTELY_LOW_INCOME_DR", "dictionary integer"): 1})

    def test_invalid_category_fails_but_documented_alias_passes(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE"]
        self.assertEqual(self.check(columns, [["2018", "spaceship", "O"]]), {(2018, "UNIT_CAT", "dictionary category"): 1})
        self.assertEqual(self.check(columns, [["2018", "SFD", "Owner"]]), {})

    def test_score_range_and_calendar_date_are_checked(self):
        found = self.check(["YEAR", "UNIT_CAT", "TENURE", "SCORE", "ENT_APPROVE_DT1"],
                           [["2018", "SFD", "O", "101", "2023-02-29"]])
        self.assertEqual({column for _, column, _ in found}, {"SCORE", "ENT_APPROVE_DT1"})

    def test_dictionary_enum_update_changes_accepted_csv_category(self):
        altered = self.altered_dictionary("UNIT_CAT", ["Starship: Test category"])
        columns = ["YEAR", "UNIT_CAT", "TENURE"]
        self.assertTrue(self.check(columns, [["2018", "SFD", "O"]], altered))
        self.assertEqual(self.check(columns, [["2018", "Starship", "O"]], altered), {})

    def test_null_absence_and_documented_iso_timestamp_pass(self):
        self.assertEqual(self.check(["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "ENT_APPROVE_DT1"],
                                    [["2018", "SFD", "O", "NULL", "2024-02-29 12:30:45"]]), {})

    def test_incentive_multi_select_validates_each_dictionary_atom(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "DENSITY_BONUS_INCENTIVES"]
        self.assertEqual(self.check(columns, [["2018", "SFD", "O",
                                               "On-Site Improvements, Development Standards Modification"]]), {})
        self.assertEqual(set(self.check(columns, [["2018", "SFD", "O", "On-Site Improvements, Unknown Incentive"]])),
                         {(2018, "DENSITY_BONUS_INCENTIVES", "dictionary category atoms")})

    def test_historic_sites_zero_is_a_year_scoped_export_code(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "HISTORIC_SITES"]
        self.assertEqual(self.check(columns, [["2018", "SFD", "O", "0"], ["2024", "SFD", "O", "0"]]), {})
        self.assertEqual(set(self.check(columns, [["2025", "SFD", "O", "0"]])),
                         {(2025, "HISTORIC_SITES", "dictionary category")})
        self.assertEqual(set(self.check(columns, [["2018", "SFD", "O", "[0]"]])),
                         {(2018, "HISTORIC_SITES", "dictionary category")})

    def test_non_ascii_digits_fail_numeric_and_date_checks(self):
        found = self.check(["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "SCORE", "ENT_APPROVE_DT1"],
                           [["2018", "SFD", "O", "５５", "٥", "２０２３-01-05"]])
        self.assertEqual(set(found), {(2018, "ACUTELY_LOW_INCOME_DR", "dictionary integer"),
                                      (2018, "SCORE", "dictionary float"),
                                      (2018, "SCORE", "dictionary range 0-100"),
                                      (2018, "ENT_APPROVE_DT1", "dictionary calendar date")})

    def test_a_row_without_a_whole_number_year_is_reported_not_skipped(self):
        found = self.check(["YEAR", "UNIT_CAT", "TENURE"],
                           [["2018", "SFD", "O"], ["", "spaceship", "O"], ["N/A", "SFD", "O"], ["2023.5", "SFD", "O"]])
        self.assertEqual(found, {(0, "YEAR", "dictionary reporting year"): 3})

    def test_score_bounds_are_read_from_the_dictionary(self):
        altered = self.altered_dictionary("SCORE", ["10-20"])
        columns = ["YEAR", "UNIT_CAT", "TENURE", "SCORE"]
        self.assertEqual(self.check(columns, [["2018", "SFD", "O", "15"]], altered), {})
        self.assertTrue(self.check(columns, [["2018", "SFD", "O", "25"]], altered))


if __name__ == "__main__":
    unittest.main()
