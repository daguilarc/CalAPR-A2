"""Tests for data-cleanup/template_validator.py.

Spec fixtures are synthetic; real-workbook extraction checks skip when the
templates are absent. Run: python3 -m unittest -v
"""
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
import importlib.util

import openpyxl
from openpyxl.worksheet.datavalidation import DataValidation

THIS_DIR = Path(__file__).resolve().parent
DATA = THIS_DIR.parent / "data-cleanup"
WORKBOOKS = sorted(p for p in DATA.glob("*.xlsm") if not p.name.startswith("~$"))  # skip Excel lock files

_spec = importlib.util.spec_from_file_location(
    "template_validator", DATA / "template_validator.py")
template_validator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(template_validator)
a2_header_to_apr_columns = template_validator.a2_header_to_apr_columns
build_canonical = template_validator.build_canonical
extract_spec = template_validator.extract_spec
workbook_dataframe = template_validator.workbook_dataframe
known_custom_rule = template_validator.known_custom_rule

# Real header letters/names shared by every era's Table A2 (verified against
# the .xlsm templates); needed to exercise the a2_header -> APR mapping.
XLOW_HEADERS = {"AI": "A2_13_xLow", "H": "A2_4_vLowDeed", "I": "A2_4_vLowNone",
                "Q": "A2_7_vLowDeed", "R": "A2_7_vLowNone",
                "Z": "A2_10_vLowDeed", "AA": "A2_10_vLowNone"}
KNOWN_XLOW_FORMULA = template_validator.KNOWN_XLOW_CUSTOM_FORMULA


X14_NS = ('xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main" '
          'xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main"')


def make_template(path, headers, main_rules=(), x14_rules=(), year=2020, cells=None):
    """Write a synthetic one-sheet template: header row 6, data rows 13..1000.
    main_rules: (type, formula1, formula2, sqref); x14_rules: same shape,
    injected into the sheet XML as x14 extension validations."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Table A2"
    for col, name in headers.items():
        ws[f"{col}6"] = name
    ws["A12"] = "Summary Row: Start Data Entry Below"
    ws["A1000"] = "x"
    for addr, value in (cells or {}).items():
        ws[addr] = value
    if year is not None:
        start = wb.create_sheet("Start Here")
        start["A5"] = "Reporting Calendar Year"
        start["B5"] = year
    for rtype, f1, f2, sqref in main_rules:
        ws.add_data_validation(DataValidation(
            type=rtype, formula1=f1, formula2=f2,
            operator="between" if f2 is not None else None, sqref=sqref))
    wb.save(path)
    if not x14_rules:
        return
    body = "".join(
        f'<x14:dataValidation type="{t}"'
        f'{" operator=\"between\"" if f2 is not None else ""} allowBlank="1">'
        f'<x14:formula1><xm:f>{f1}</xm:f></x14:formula1>'
        + (f'<x14:formula2><xm:f>{f2}</xm:f></x14:formula2>' if f2 is not None else "")
        + f'<xm:sqref>{sq}</xm:sqref></x14:dataValidation>'
        for t, f1, f2, sq in x14_rules)
    ext = (f'<extLst><ext uri="{{CCE6A557-97BC-4b89-ADB6-D9C93CAAB3DF}}" {X14_NS}>'
           f'<x14:dataValidations count="{len(x14_rules)}">{body}'
           f'</x14:dataValidations></ext></extLst>')
    tmp = Path(str(path) + ".tmp")
    with zipfile.ZipFile(path) as zin, zipfile.ZipFile(tmp, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":  # Table A2 is sheet 1
                data = data.decode().replace("</worksheet>", ext + "</worksheet>").encode()
            zout.writestr(item, data)
    tmp.replace(path)


BASE_HEADERS = {"A": "A2_1_ID", "B": "A2_18_Affordable", "C": "A2_2_Unit",
                "D": "A2_3_Tenure"}


class HeaderlessColumnTests(unittest.TestCase):
    """F1: a data-area rule on a column with no header must be listed."""
    REASON = "column has no header in this template"

    def test_main_rule_on_headerless_column_is_unenforced(self):
        """§10.1 failure caught: the asserted behavior “main rule on headerless column is unenforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, main_rules=[("whole", "0", "100", "E13:E1000")])
        spec = extract_spec(path)
        hits = [u for u in spec["unenforced"] if u["reason"] == self.REASON]
        self.assertEqual([(u["column"], u["source"], u["type"]) for u in hits],
                         [("E", "main", "whole")])
        self.assertEqual(spec["rules"], [])

    def test_x14_rule_on_headerless_column_is_unenforced(self):
        """§10.1 failure caught: the asserted behavior “x14 rule on headerless column is unenforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, x14_rules=[("whole", "0", "100", "E13:E1000")])
        spec = extract_spec(path)
        hits = [u for u in spec["unenforced"] if u["reason"] == self.REASON]
        self.assertEqual([(u["column"], u["source"], u["type"]) for u in hits],
                         [("E", "x14", "whole")])
        self.assertEqual(spec["rules"], [])


class ShadowingTests(unittest.TestCase):
    """F8: a later rule is shadowed only when earlier rules cover all of its
    data-area rows; a partial overlap keeps it enforced and flags it."""

    def _spec(self, rules):
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, main_rules=rules)
        return extract_spec(path)

    def test_partial_overlap_keeps_later_rule_and_flags_it(self):
        """§10.1 failure caught: the asserted behavior “partial overlap keeps later rule and flags it” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        spec = self._spec([("whole", "0", "20", "C13:C100"),
                           ("whole", "0", "100", "C50:C200")])
        got = [(r["formula2"], r.get("partial_overlap", False)) for r in spec["rules"]]
        self.assertEqual(got, [("20", False), ("100", True)])
        self.assertEqual([u for u in spec["unenforced"] if "shadowed" in u["reason"]], [])

    def test_fully_covered_later_rule_is_shadowed(self):
        """§10.1 failure caught: the asserted behavior “fully covered later rule is shadowed” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        spec = self._spec([("whole", "0", "20", "C13:C100"),
                           ("whole", "0", "5", "C20:C30")])
        self.assertEqual([r["formula2"] for r in spec["rules"]], ["20"])
        self.assertEqual([u["formula2"] for u in spec["unenforced"]
                          if "shadowed" in u["reason"]], ["5"])

    def test_coverage_by_union_of_earlier_rules_is_shadowed(self):
        """§10.1 failure caught: the asserted behavior “coverage by union of earlier rules is shadowed” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        spec = self._spec([("whole", "0", "1", "D13:D50"),
                           ("whole", "0", "2", "D51:D100"),
                           ("whole", "0", "3", "D13:D100")])
        self.assertEqual([r["formula2"] for r in spec["rules"]], ["1", "2"])
        self.assertEqual([u["formula2"] for u in spec["unenforced"]
                          if "shadowed" in u["reason"]], ["3"])


class CanonicalTests(unittest.TestCase):
    def _specs(self):
        s2024 = {"workbook": "T2024.xlsm", "sha256": "x", "header_row": 6,
                 "reporting_year": 2024,
                 "extracted_at": "2026-11-16T00:00:00",
                 "unspecified_type_slots": 0,
                 "headers": {"F": "A2_2_Unit"},
                 "rules": [{"a2_header": "A2_2_Unit", "column": "F", "type": "list",
                            "formula1": '"SFA,SFD"', "formula2": None,
                            "operator": None, "source": "main"}]}
        s2019 = {**s2024, "workbook": "T2019.xlsm", "reporting_year": 2019,
                 "rules": [{**s2024["rules"][0],
                            "formula1": '"SFA,SFD,2 to 4,5+,ADU,MH"'}]}
        return s2024, s2019

    def test_merge_keeps_provenance_and_years(self):
        """§10.1 failure caught: the asserted behavior “merge keeps provenance and years” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, s2019 = self._specs()
        c = build_canonical([s2024, s2019])
        # Different formulas are different rules: both survive, each carrying
        # its own provenance and reporting years.
        self.assertEqual(len(c["rules"]), 2)
        by_formula = {r["formula1"]: r for r in c["rules"]}
        self.assertEqual(by_formula['"SFA,SFD"']["templates"], ["T2024.xlsm"])
        self.assertEqual(by_formula['"SFA,SFD"']["years"], [2024])
        self.assertEqual(by_formula['"SFA,SFD,2 to 4,5+,ADU,MH"']["years"], [2019])
        self.assertNotIn("min_year", c["rules"][0])
        self.assertEqual([w["reporting_year"] for w in c["workbooks"]], [2019, 2024])

    def test_years_come_from_the_spec_not_the_filename(self):
        """§10.1 failure caught: the asserted behavior “years come from the spec not the filename” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, _ = self._specs()
        s2024["reporting_year"] = 2019  # file says 2024, Start Here B5 says 2019
        self.assertEqual(build_canonical([s2024])["rules"][0]["years"], [2019])

    def test_equivalent_lists_in_different_spellings_merge_with_year_union(self):
        # Older forms store "Y,N", newer ones a JSON array: one rule, both years.
        """§10.1 failure caught: the asserted behavior “equivalent lists in different spellings merge with year union” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, s2019 = self._specs()
        s2024["rules"][0]["formula1"] = '["N","Y"]'
        s2019["rules"][0]["formula1"] = '"Y,N"'
        c = build_canonical([s2024, s2019])
        self.assertEqual(len(c["rules"]), 1)
        self.assertEqual(c["rules"][0]["years"], [2019, 2024])
        self.assertEqual(sorted(c["rules"][0]["templates"]), ["T2019.xlsm", "T2024.xlsm"])
        self.assertIn("assumptions", c)

    def test_mapping_derived_from_repair_script(self):
        """§10.1 failure caught: the asserted behavior “mapping derived from repair script” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        m = a2_header_to_apr_columns({"A2_2_Unit", "A2_3_Tenure", "A2_1_Current"})
        self.assertEqual(m["A2_2_Unit"], "UNIT_CAT")
        self.assertEqual(m["A2_3_Tenure"], "TENURE")
        self.assertEqual(m["A2_1_Current"], "APN")

    def test_unsupported_operator_is_recorded_unenforced(self):
        # Audit finding 2: such rules vanished from both lists.
        """§10.1 failure caught: the asserted behavior “unsupported operator is recorded unenforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, _ = self._specs()
        s2024["rules"] = [{"a2_header": "A2_2_Unit", "column": "F",
                           "type": "whole", "formula1": "5", "formula2": None,
                           "operator": "notEqual", "source": "main"}]
        c = build_canonical([s2024])
        self.assertEqual(c["rules"], [])
        self.assertEqual([u["reason"] for u in c["unenforced"]],
                         ["operator 'notEqual' not supported"])

    def test_unmapped_column_is_recorded_unenforced(self):
        # A rule on a template column the APR CSV does not carry must be
        # visible as unenforced, not dropped silently.
        """§10.1 failure caught: the asserted behavior “unmapped column is recorded unenforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, _ = self._specs()
        s2024["headers"]["O"] = "A2_99_NotInCsv"
        s2024["rules"] = [{"a2_header": "A2_99_NotInCsv", "column": "O",
                           "type": "date", "formula1": "18264", "formula2": None,
                           "operator": None, "source": "main"}]
        c = build_canonical([s2024])
        self.assertEqual(c["rules"], [])
        self.assertEqual([u["reason"] for u in c["unenforced"]],
                         ["template column not in the APR CSV mapping"])

    def test_spec_json_round_trip(self):
        """§10.1 failure caught: the asserted behavior “spec json round trip” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        s2024, _ = self._specs()
        text = json.dumps(build_canonical([s2024]))
        self.assertEqual(json.loads(text)["rules"], build_canonical([s2024])["rules"])


class CustomClassificationTests(unittest.TestCase):
    """Drift gate: the extracted formula must equal the known constant
    (whitespace-normalized) and its own cell addresses must resolve."""

    def test_known_formula_classifies_enforced(self):
        """§10.1 failure caught: the asserted behavior “known formula classifies enforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        known = known_custom_rule(KNOWN_XLOW_FORMULA, XLOW_HEADERS, "AI")
        self.assertIsNotNone(known)
        self.assertEqual(known["target_header"], "A2_13_xLow")
        self.assertEqual(known["target_column"], "AI")
        self.assertTrue(known["numeric"])
        self.assertEqual(sorted(known["reference_pairs"]),
                         sorted([["A2_10_vLowDeed", "A2_10_vLowNone"],
                                 ["A2_7_vLowDeed", "A2_7_vLowNone"],
                                 ["A2_4_vLowDeed", "A2_4_vLowNone"]]))

    def test_perturbed_formula_is_drift_not_enforced(self):
        """§10.1 failure caught: the asserted behavior “perturbed formula is drift not enforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        drifted = KNOWN_XLOW_FORMULA.replace("SUM(Z13:AA13)", "SUM(Z13:AB13)")
        self.assertIsNone(known_custom_rule(drifted, XLOW_HEADERS, "AI"))

    def test_whitespace_does_not_defeat_match(self):
        """§10.1 failure caught: the asserted behavior “whitespace does not defeat match” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        spaced = KNOWN_XLOW_FORMULA.replace("SUM(", "SUM( ").replace(",OR", ", OR")
        self.assertIsNotNone(known_custom_rule(spaced, XLOW_HEADERS, "AI"))

    def test_sqref_column_disagreeing_with_formula_is_drift(self):
        """§10.1 failure caught: the asserted behavior “sqref column disagreeing with formula is drift” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        self.assertIsNone(known_custom_rule(KNOWN_XLOW_FORMULA, XLOW_HEADERS, "AJ"))


class CanonicalCustomTests(unittest.TestCase):
    def _spec(self):
        return {"workbook": "T2024.xlsm", "sha256": "x", "header_row": 6,
                "reporting_year": 2024, "extracted_at": "2026-11-16T00:00:00",
                "unspecified_type_slots": 0, "headers": dict(XLOW_HEADERS),
                "unenforced": [],
                "rules": [{"a2_header": "A2_13_xLow", "column": "AI",
                           "type": "custom", "formula1": KNOWN_XLOW_FORMULA,
                           "formula2": None, "operator": None, "source": "main",
                           "custom": {"target_header": "A2_13_xLow",
                                      "target_column": "AI", "numeric": True,
                                      "row_anchor": 13,
                                      "reference_pairs":
                                          [["A2_10_vLowDeed", "A2_10_vLowNone"],
                                           ["A2_7_vLowDeed", "A2_7_vLowNone"],
                                           ["A2_4_vLowDeed", "A2_4_vLowNone"]]}}]}

    def test_enforced_custom_rule_passes_through_to_canonical(self):
        """§10.1 failure caught: the asserted behavior “enforced custom rule passes through to canonical” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        c = build_canonical([self._spec()])
        customs = [r for r in c["rules"] if r["type"] == "custom"]
        self.assertEqual(len(customs), 1)
        rule = customs[0]
        self.assertEqual(rule["apr_column"], "EXTR_LOW_INCOME_UNITS")
        self.assertEqual(rule["interpreted_operator"], "custom")
        self.assertEqual(rule["years"], [2024])
        self.assertEqual(rule["custom"]["reference_apr_columns"],
                         [["CO_VLOW_INCOME_DR", "CO_VLOW_INCOME_NDR"],
                          ["BP_VLOW_INCOME_DR", "BP_VLOW_INCOME_NDR"],
                          ["VLOW_INCOME_DR", "VLOW_INCOME_NDR"]])

    def test_enforced_custom_leaves_unenforced_free_of_custom_entries(self):
        """§10.1 failure caught: the asserted behavior “enforced custom leaves unenforced free of custom entries” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        c = build_canonical([self._spec()])
        self.assertEqual([u for u in c["unenforced"]
                          if u.get("type") == "custom"], [])

    def test_unenforced_entries_not_duplicated(self):
        # Regression: build_canonical appended every spec unenforced entry twice.
        """§10.1 failure caught: the asserted behavior “unenforced entries not duplicated” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        spec = self._spec()
        spec["unenforced"] = [{"a2_header": "A2_2_Unit", "column": "F",
                               "type": "list", "formula1": None,
                               "source": "main", "reason": "template strip"}]
        c = build_canonical([spec])
        strips = [u for u in c["unenforced"] if u.get("reason") == "template strip"]
        self.assertEqual(len(strips), 1)


REPAIR = importlib.util.module_from_spec(
    importlib.util.spec_from_file_location("repair_under_test",
                                           DATA / "tablea2_parsefilter_repair.py"))
REPAIR.__spec__.loader.exec_module(REPAIR)


class VocabularyTests(unittest.TestCase):
    """The verified tenure vocabulary has one source used by schema building."""

    def test_tenure_translation_has_one_source(self):
        """§10.1 failure caught: the asserted behavior “tenure translation has one source” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        import sys
        sys.path.insert(0, str(DATA))
        import form_schema
        self.assertEqual(REPAIR.FORM_TO_CSV_TENURE, {"R": "Renter", "O": "Owner"})
        self.assertIs(form_schema.FORM_TO_CSV_TENURE,
                      template_validator._repair_module().FORM_TO_CSV_TENURE)


class ExportZeroColumnTests(unittest.TestCase):
    """Measured published-CSV zero adaptations are Pandera schema inputs."""

    def test_schema_names_zero_compatibility_columns(self):
        """§10.1 failure caught: the asserted behavior “schema names zero compatibility columns” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        import sys
        sys.path.insert(0, str(DATA))
        import form_schema
        self.assertEqual(form_schema.CSV_ZERO_ALLOWED_COLUMNS,
                         frozenset(("DEM_OR_DES_UNITS", "DEM_DES_UNITS_OWN_RENT")))


class DateMappingTests(unittest.TestCase):
    """The form's date columns map to the CSV's date columns (one mapping, in the
    repair script); workbook datetimes render as YYYY-MM-DD."""
    DATES = {"A2_5_Date": "ENT_APPROVE_DT1", "A2_8_Date": "BP_ISSUE_DT1",
             "A2_10_Date": "CO_ISSUE_DT1"}

    def test_extractor_maps_the_three_date_headers(self):
        """§10.1 failure caught: the asserted behavior “extractor maps the three date headers” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        m = a2_header_to_apr_columns(set(self.DATES) | {"A2_3_Tenure"})
        for header, col in self.DATES.items():
            self.assertEqual(m[header], col)
        self.assertEqual(m["A2_3_Tenure"], "TENURE")

    def test_unrequested_date_header_is_not_invented(self):
        """§10.1 failure caught: the asserted behavior “unrequested date header is not invented” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        self.assertNotIn("A2_5_Date", a2_header_to_apr_columns({"A2_3_Tenure"}))

    def test_repair_script_copies_the_same_dates(self):
        """§10.1 failure caught: the asserted behavior “repair script copies the same dates” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        self.assertEqual(dict(REPAIR.XLSM_TO_APR_DATE), self.DATES)
        self.assertEqual(template_validator.A2_DATE_TO_APR_COLUMNS, self.DATES)
        mapped = REPAIR.map_a2_row_to_apr_record(
            {"A2_5_Date": "2023-06-15 00:00:00", "A2_8_Date": "x"}, {})
        self.assertEqual(mapped["ENT_APPROVE_DT1"], "2023-06-15")
        self.assertNotIn("BP_ISSUE_DT1", mapped)

    def test_workbook_datetimes_render_as_iso_dates(self):
        """§10.1 failure caught: the asserted behavior “workbook datetimes render as iso dates” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        import datetime
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        headers = {**BASE_HEADERS, "E": "A2_5_Date"}
        make_template(path, headers, cells={"E13": datetime.datetime(2023, 6, 15)})
        spec = extract_spec(path)
        df = workbook_dataframe(path, spec)
        # row 1000 is make_template's "x" sentinel row, hence the second row
        self.assertEqual(df["ENT_APPROVE_DT1"].tolist()[0], "2023-06-15")


class ReportingYearTests(unittest.TestCase):
    """Revision 5 item 4: the form's year is Start Here!B5, not the filename."""

    def test_extract_spec_reads_start_here_b5_not_the_filename(self):
        """§10.1 failure caught: the asserted behavior “extract spec reads start here b5 not the filename” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, year=2021)
        self.assertEqual(extract_spec(path)["reporting_year"], 2021)

    def test_missing_start_here_is_fatal_not_guessed(self):
        """§10.1 failure caught: the asserted behavior “missing start here is fatal not guessed” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, year=None)
        with self.assertRaises(SystemExit):
            extract_spec(path)

    def test_non_year_b5_is_fatal(self):
        """§10.1 failure caught: the asserted behavior “non year b5 is fatal” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        path = Path(tempfile.mkdtemp()) / "T2020.xlsx"
        make_template(path, BASE_HEADERS, year="soon")
        with self.assertRaises(SystemExit):
            extract_spec(path)


class RepairTenureTranslationTests(unittest.TestCase):
    """Revision 5 item 5: recovered rows use the published CSV's vocabulary."""

    def test_form_codes_become_csv_words(self):
        """§10.1 failure caught: the asserted behavior “form codes become csv words” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        for code, word in (("O", "Owner"), ("R", "Renter")):
            got = REPAIR.map_a2_row_to_apr_record({"A2_3_Tenure": code}, {})
            self.assertEqual(got["TENURE"], word)

    def test_other_values_pass_through(self):
        """§10.1 failure caught: the asserted behavior “other values pass through” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        for v in ("", "Owner", "X"):
            got = REPAIR.map_a2_row_to_apr_record({"A2_3_Tenure": v}, {})
            self.assertEqual(got["TENURE"], v)

    def test_demolition_columns_unchanged_open_finding(self):
        """§10.1 failure caught: the asserted behavior “demolition columns unchanged open finding” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        got = REPAIR.map_a2_row_to_apr_record(
            {"A2_20_Dest": "Demolished", "A2_20_Demo": "O"}, {})
        self.assertEqual((got["DEM_OR_DES_UNITS"], got["DEM_DES_UNITS_OWN_RENT"]),
                         ("Demolished", "O"))


class WorkbookExtractionTests(unittest.TestCase):
    def test_extract_canonical_and_workbook_rows(self):
        # Newest template: the era whose data-area rules live in x14 extensions.
        """§10.1 failure caught: the asserted behavior “extract canonical and workbook rows” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        newest = max(WORKBOOKS, key=lambda p: re.search(r"(?:19|20)\d{2}", p.stem).group())
        spec = extract_spec(newest)
        self.assertEqual(spec["header_row"], 6)
        self.assertIn("sha256", spec)
        self.assertIn("data_start", spec)
        canonical = build_canonical([spec])
        self.assertGreater(len(canonical["rules"]), 30)
        self.assertTrue(any("x14" in r["sources"] for r in canonical["rules"]),
                        "expected x14 extension rules in the newest template")
        control = workbook_dataframe(newest, spec)
        self.assertGreater(len(control), 0)
    # The extracted flags must match each template's Worksheet_Change macro.
    def test_multi_select_columns_read_from_each_template_macro(self):
        # From each template's Table A2 Worksheet_Change macro (2026-11-17);
        # Bell2019's multi-select line is commented out.
        """§10.1 failure caught: the asserted behavior “multi select columns read from each template macro” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        expected = {"Bell2019.xlsm": [], "Ceres2020.xlsm": ["AL", "AM"],
                    "Colfax2021.xlsm": ["AL", "AM", "AU"],
                    "Hesperia2022.xlsm": ["AL", "AM", "AU"],
                    "Irvine2022.xlsm": ["AL", "AM", "AU"],
                    "Bell2023.xlsm": ["AJ", "AL", "AM", "AU"],
                    "Campbell2024.xlsm": ["AJ", "AL", "AM", "AU"],
                    "Hesperia2023.xlsm": ["AJ", "AL", "AM", "AU"],
                    "Hesperia2024.xlsm": ["AJ", "AL", "AM", "AU"]}
        import openpyxl
        for wb in WORKBOOKS:
            with self.subTest(workbook=wb.name):
                codename = openpyxl.load_workbook(wb)[template_validator.SHEET] \
                    .sheet_properties.codeName
                self.assertEqual(sorted(template_validator._multi_select_columns(
                    wb, codename)), expected[wb.name])


    def test_data_end_stops_before_overflow_block(self):
        # Keep the extracted data-area boundary before the overflow block.
        """§10.1 failure caught: the asserted behavior “data end stops before overflow block” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        expected = {"Bell2019.xlsm": 1000, "Hesperia2022.xlsm": 1000,
                    "Irvine2022.xlsm": 2496, "Bell2023.xlsm": 1000,
                    "Hesperia2024.xlsm": 661}
        for wb in WORKBOOKS:
            if wb.name in expected:
                with self.subTest(workbook=wb.name):
                    self.assertEqual(extract_spec(wb)["data_end"], expected[wb.name])

    def test_duplicate_rule_on_same_cells_first_wins(self):
        # Audit finding 4: AT13:AT1000 carries 0..20 then 0..100. Excel
        # (queried 2026-11-17, Campbell2024 AT13/AT500/AT1000) applies 0..20.
        """§10.1 failure caught: the asserted behavior “duplicate rule on same cells first wins” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        wb = next(w for w in WORKBOOKS if w.name == "Campbell2024.xlsm")
        spec = extract_spec(wb)
        at = [(r["formula1"], r["formula2"]) for r in spec["rules"]
              if r["column"] == "AT"]
        self.assertEqual(at, [("0", "20")])
        shadowed = [u for u in spec["unenforced"]
                    if u.get("column") == "AT" and "shadowed" in u["reason"]]
        self.assertEqual([u["formula2"] for u in shadowed], ["100"])

    def test_headerless_data_rules_listed_in_2021_template(self):
        # F1 on the real template: AS..AV have no header in Colfax2021 yet
        # carry data-area rules (AS decimal, AT whole x2, AU/AV x14 lists).
        """§10.1 failure caught: the asserted behavior “headerless data rules listed in 2021 template” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        wb = next(w for w in WORKBOOKS if w.name == "Colfax2021.xlsm")
        spec = extract_spec(wb)
        got = {u["column"] for u in spec["unenforced"]
               if u["reason"] == "column has no header in this template"}
        self.assertGreaterEqual(got, {"AS", "AT", "AU", "AV"})


    def test_perturbed_formula_in_real_template_goes_unenforced(self):
        # Drift gate end-to-end: one changed comparator column (Z->AB, a real
        # header) in the shipped .xlsm must disable enforcement, not silently
        # enforce different semantics.
        """§10.1 failure caught: the asserted behavior “perturbed formula in real template goes unenforced” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        src = max(WORKBOOKS, key=lambda p: re.search(r"(?:19|20)\d{2}", p.stem).group())
        dst = Path(tempfile.mkdtemp()) / "drifted.xlsm"
        with zipfile.ZipFile(src) as zin, \
                zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if b"SUM(Z13:AA13)" in data:
                    data = data.replace(b"SUM(Z13:AA13)", b"SUM(Z13:AB13)")
                zout.writestr(item, data)
        spec = extract_spec(dst)
        self.assertEqual([r for r in spec["rules"] if r["type"] == "custom"], [])
        drifted = [u for u in spec["unenforced"] if u.get("type") == "custom"]
        self.assertEqual(len(drifted), 1)
        self.assertEqual(drifted[0]["reason"], "template formula changed")

    def test_reporting_years_of_the_nine_workbooks(self):
        # Start Here!B5 read from each workbook, 2026-11-18.
        """§10.1 failure caught: the asserted behavior “reporting years of the nine workbooks” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        expected = {"Bell2019.xlsm": 2019, "Bell2023.xlsm": 2023,
                    "Campbell2024.xlsm": 2024, "Ceres2020.xlsm": 2020,
                    "Colfax2021.xlsm": 2021, "Hesperia2022.xlsm": 2022,
                    "Hesperia2023.xlsm": 2023, "Hesperia2024.xlsm": 2024,
                    "Irvine2022.xlsm": 2022}
        for wb in WORKBOOKS:
            with self.subTest(workbook=wb.name):
                self.assertEqual(extract_spec(wb)["reporting_year"], expected[wb.name])

    def test_blank_b5_form_uses_named_year(self):
        # Catches the shipped 2025 form exiting on blank Start Here!B5; Diego, publishing 2025 housing counts, hits this failure.
        """§10.1 failure caught: the asserted behavior “blank b5 form uses named year” regresses; Diego, who relies on extracted form rules when reviewing APR data, could receive an incorrect result for that case."""
        form = DATA / "forms" / "hcd-apr-form-cy2018-2025.xlsm"
        self.assertEqual(extract_spec(form)["reporting_year"], 2025)


if __name__ == "__main__":
    unittest.main()

