"""Dictionary-only controls for the annual chunked CSV validation runner."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data-cleanup"
sys.path.insert(0, str(DATA))
from dictionary_schema import DICTIONARY_PATH
from run_form_schema_p2 import validate_file


class DictionaryRunnerControls(unittest.TestCase):
    """Protect Diego's all-year published CSV check, including its 2018 coverage."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_csv(self, name, columns, rows):
        path = self.root / name
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            writer.writerows(rows)
        return path

    def test_all_years_and_empty_typed_cells_pass_with_explicit_provenance(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "ENT_APPROVE_DT1", "SCORE"]
        rows = [[str(y), "SFD", "O", "", "", ""] for y in range(2018, 2026)]
        result = validate_file(self.write_csv("years.csv", columns, rows), chunk_rows=2)
        self.assertEqual(result["status"], "passed", result["errors"])
        self.assertEqual(result["validated_rows"], 8)
        self.assertEqual(result["unvalidated_rows"], 0)
        self.assertEqual(set(result["years"]), {str(y) for y in range(2018, 2026)})
        for item in result["years"].values():
            self.assertIn("UNIT_CAT", item["dictionary"]["validated_fields"])
            self.assertIn("APN", item["dictionary"]["absent_fields"])
            self.assertTrue(item["dictionary"]["dictionary_source_sha256"])

    def test_invalid_numeric_token_fails_and_reports_csv_ordinal(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR"]
        result = validate_file(self.write_csv("numeric.csv", columns,
                                 [["2018", "SFD", "O", "12x"]]), chunk_rows=1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["violations"][0]["column"], "ACUTELY_LOW_INCOME_DR")
        self.assertEqual(result["violations"][0]["examples"][0]["row"], 2)

    def test_invalid_category_fails_but_documented_alias_passes(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE"]
        bad = validate_file(self.write_csv("category.csv", columns,
                              [["2018", "spaceship", "O"]]), chunk_rows=1)
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(bad["violations"][0]["column"], "UNIT_CAT")
        good = validate_file(self.write_csv("alias.csv", columns,
                               [["2018", "SFD", "Owner"]]), chunk_rows=1)
        self.assertEqual(good["status"], "passed", good["errors"])

    def test_score_range_and_calendar_date_are_checked(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "SCORE", "ENT_APPROVE_DT1"]
        result = validate_file(self.write_csv("range.csv", columns,
                    [["2018", "SFD", "O", "101", "2023-02-29"]]), chunk_rows=1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual({v["column"] for v in result["violations"]}, {"SCORE", "ENT_APPROVE_DT1"})

    def test_ambiguous_options_are_reported_as_skipped(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "APPROVE_SB35", "FIN_ASSIST_NAME"]
        result = validate_file(self.write_csv("skipped.csv", columns,
                    [["2024", "SFD", "O", "anything", "anything"]]), chunk_rows=1)
        self.assertEqual(result["status"], "passed", result["errors"])
        skipped = result["years"]["2024"]["dictionary"]["skipped_fields"]
        self.assertIn("APPROVE_SB35", skipped)
        self.assertIn("FIN_ASSIST_NAME", skipped)


    def test_dictionary_enum_update_changes_accepted_csv_category(self):
        import json
        dictionary = json.loads(DICTIONARY_PATH.read_text(encoding="utf-8"))
        unit_cat = next(field for field in dictionary["fields"] if field["name"] == "UNIT_CAT")
        unit_cat["valid_values"] = ["Starship: Test category"]
        fixture = self.root / "altered-dictionary.json"
        fixture.write_text(json.dumps(dictionary), encoding="utf-8")
        columns = ["YEAR", "UNIT_CAT", "TENURE"]
        old_value = validate_file(self.write_csv("old-category.csv", columns, [["2018", "SFD", "O"]]), spec_path=fixture)
        new_value = validate_file(self.write_csv("new-category.csv", columns, [["2018", "Starship", "O"]]), spec_path=fixture)
        self.assertEqual(old_value["status"], "failed")
        self.assertEqual(new_value["status"], "passed", new_value["errors"])

    def test_null_absence_and_documented_iso_timestamp_pass(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "ACUTELY_LOW_INCOME_DR", "ENT_APPROVE_DT1"]
        result = validate_file(self.write_csv("null-timestamp.csv", columns,
                    [["2018", "SFD", "O", "NULL", "2024-02-29 12:30:45"]]), chunk_rows=1)
        self.assertEqual(result["status"], "passed", result["errors"])


    def test_incentive_multi_select_validates_each_dictionary_atom(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "DENSITY_BONUS_INCENTIVES"]
        good = validate_file(self.write_csv("incentives-good.csv", columns,
                    [["2018", "SFD", "O", "On-Site Improvements, Development Standards Modification"]]), chunk_rows=1)
        bad = validate_file(self.write_csv("incentives-bad.csv", columns,
                    [["2018", "SFD", "O", "On-Site Improvements, Unknown Incentive"]]), chunk_rows=1)
        self.assertEqual(good["status"], "passed", good["errors"])
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(bad["violations"][0]["column"], "DENSITY_BONUS_INCENTIVES")

    def test_year_only_has_no_substantive_applicable_checks(self):
        result = validate_file(self.write_csv("year-only.csv", ["YEAR"], [["2018"]]), chunk_rows=1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("no substantive applicable dictionary checks", result["errors"][0])

    def test_historic_sites_zero_is_year_scoped_and_preserved_as_an_export_code(self):
        columns = ["YEAR", "UNIT_CAT", "TENURE", "HISTORIC_SITES"]
        historic = self.write_csv("historic-zero.csv", columns,
                    [["2018", "SFD", "O", "0"], ["2024", "SFD", "O", "0"]])
        result = validate_file(historic, chunk_rows=1)
        self.assertEqual(result["status"], "passed", result["violations"])
        self.assertEqual(result["known_export_codes"], [
            {"year": 2018, "column": "HISTORIC_SITES", "value": "0", "count": 1},
            {"year": 2024, "column": "HISTORIC_SITES", "value": "0", "count": 1},
        ])
        self.assertIn(b",0\r\n", historic.read_bytes())

        drift = validate_file(self.write_csv("historic-zero-2025.csv", columns,
                    [["2025", "SFD", "O", "0"]]), chunk_rows=1)
        self.assertEqual(drift["status"], "failed")
        self.assertEqual(drift["violations"][0]["column"], "HISTORIC_SITES")

        alternate = validate_file(self.write_csv("historic-bracket-zero.csv", columns,
                    [["2018", "SFD", "O", "[0]"]]), chunk_rows=1)
        self.assertEqual(alternate["status"], "failed")
        self.assertEqual(alternate["known_export_codes"], [])

    def test_score_bounds_are_read_from_pinned_dictionary(self):
        import json
        dictionary = json.loads(DICTIONARY_PATH.read_text(encoding="utf-8"))
        score = next(field for field in dictionary["fields"] if field["name"] == "SCORE")
        score["valid_values"] = ["10-20"]
        fixture = self.root / "score-range-dictionary.json"
        fixture.write_text(json.dumps(dictionary), encoding="utf-8")
        columns = ["YEAR", "UNIT_CAT", "TENURE", "SCORE"]
        in_range = validate_file(self.write_csv("score-in-range.csv", columns,
                    [["2018", "SFD", "O", "15"]]), spec_path=fixture)
        out_of_range = validate_file(self.write_csv("score-out-range.csv", columns,
                    [["2018", "SFD", "O", "25"]]), spec_path=fixture)
        self.assertEqual(in_range["status"], "passed", in_range["errors"])
        self.assertEqual(out_of_range["status"], "failed")

    def test_missing_input_and_bad_csv_structure_fail(self):
        missing = validate_file(self.root / "missing.csv")
        self.assertIn("required input missing", missing["errors"][0])
        short = self.root / "short.csv"
        short.write_text("YEAR,UNIT_CAT,TENURE\n2018,SFD\n", encoding="utf-8")
        result = validate_file(short)
        self.assertIn("has 2 fields", result["errors"][0])


if __name__ == "__main__":
    unittest.main()
