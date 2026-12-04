"""T6 checks for filed values, attributable cells and the CSV audit trail."""
from collections import Counter
import contextlib
import csv
import io
import json
from pathlib import Path
from runpy import run_path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd


case_helpers = run_path(str(Path(__file__).with_name("test_row_level.py")))
engine, record = (case_helpers[name] for name in ("engine", "record"))
# Filed column order from the source CSV, fixed independently of the writer.
SOURCE_COLUMNS = """
JURIS_NAME CNTY_NAME YEAR PRIOR_APN APN STREET_ADDRESS PROJECT_NAME JURS_TRACKING_ID UNIT_CAT TENURE
ACUTELY_LOW_INCOME_DR ACUTELY_LOW_INCOME_NDR EXTREMELY_LOW_INCOME_DR EXTREMELY_LOW_INCOME_NDR
VLOW_INCOME_DR VLOW_INCOME_NDR LOW_INCOME_DR LOW_INCOME_NDR MOD_INCOME_DR MOD_INCOME_NDR
ABOVE_MOD_INCOME ENT_APPROVE_DT1 NO_ENTITLEMENTS
BP_ACUTELY_LOW_INCOME_DR BP_ACUTELY_LOW_INCOME_NDR BP_EXTREMELY_LOW_INCOME_DR BP_EXTREMELY_LOW_INCOME_NDR
BP_VLOW_INCOME_DR BP_VLOW_INCOME_NDR BP_LOW_INCOME_DR BP_LOW_INCOME_NDR BP_MOD_INCOME_DR BP_MOD_INCOME_NDR
BP_ABOVE_MOD_INCOME BP_ISSUE_DT1 NO_BUILDING_PERMITS
CO_ACUTELY_LOW_INCOME_DR CO_ACUTELY_LOW_INCOME_NDR CO_EXTREMELY_LOW_INCOME_DR CO_EXTREMELY_LOW_INCOME_NDR
CO_VLOW_INCOME_DR CO_VLOW_INCOME_NDR CO_LOW_INCOME_DR CO_LOW_INCOME_NDR CO_MOD_INCOME_DR CO_MOD_INCOME_NDR
CO_ABOVE_MOD_INCOME CO_ISSUE_DT1 NO_OTHER_FORMS_OF_READINESS EXTR_LOW_INCOME_UNITS APPROVE_SB35
HISTORIC_SITES INFILL_UNITS FIN_ASSIST_NAME DR_TYPE NO_FA_DR TERM_AFF_DR DEM_DES_UNITS DEM_OR_DES_UNITS
DEM_DES_UNITS_OWN_RENT DENSITY_BONUS_TOTAL DENSITY_BONUS_NUMBER_OTHER_INCENTIVES DENSITY_BONUS_INCENTIVES
DENSITY_BONUS_RECEIVE_REDUCTION NOTES LATITUDE LONGITUDE STD_ADDRESS SCORE
""".split()


def source(year, address, *, ent="", permit="", completion="", **fields):
    row = dict.fromkeys(SOURCE_COLUMNS, "")
    row.update(record(address, permit=f"X-{address.split()[0]}"))
    row["YEAR"] = str(year)
    for (prefix, date_col, count_col), date in zip(engine.STAGES.values(), (ent, permit, completion)):
        row[date_col] = date
        row[count_col] = row[prefix + "VLOW_INCOME_DR"] = "1" if date else ""
    row.update(fields)
    return row


def prepare(rows, *, corrections=(), invalid_sources=(), workbook_typos=()):
    prefilter = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
    accepted = [pos for pos in range(1, len(prefilter) + 1) if pos not in invalid_sources]
    eligible = prefilter.iloc[[src - 1 for src in accepted]]
    overrides, interpretations = engine.interpret_dates(prefilter, corrections)
    all_cells = engine.build_cells(prefilter, overrides)
    cells = all_cells[all_cells["src"].isin(accepted)]
    evidence = engine.build_row_identity(eligible, source_positions=accepted)
    row_rules = engine.resolve_rows(eligible, cells, evidence, source_positions=accepted)
    p6 = engine.resolve_cells(cells, evidence, row_rules)
    p7 = engine.resolve_granularity(eligible, cells, evidence, p6, source_positions=accepted)
    result = engine.materialize(prefilter.copy(), cells, row_rules, p7.cell_dispositions,
                               interpretations=interpretations, correction_entries=corrections,
                               invalid_sources=invalid_sources, workbook_typos=workbook_typos)
    return prefilter, result


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class MaterializeTests(unittest.TestCase):
    def assert_tiers(self, rows):
        for row in rows:
            for prefix, _, count_col in engine.STAGES.values():
                tier_columns = engine.stage_tier_cols(row)[prefix]
                self.assertEqual(len(tier_columns), 11)
                self.assertEqual(sum(int(row.get(name) or 0) for name in tier_columns), int(row[count_col] or 0))

    def assert_demolition(self, prefilter, cleaned, log):
        dropped = {r["src"] for r in log if r["action"] in ("row_removed", "row_deduplicated")}
        expected = sum(int(r["DEM_DES_UNITS"] or 0) for r in prefilter if r["src"] not in dropped)
        self.assertEqual(sum(int(r["DEM_DES_UNITS"] or 0) for r in cleaned), expected)

    def test_csv_outputs_order_relocations_tiers_and_demolition(self):
        prefilter, result = prepare([
            source(2025, "10 Pine St", ent="2023-04-03", completion="2024-05-01",
                   DEM_DES_UNITS="3", EXTR_LOW_INCOME_UNITS="1", NOTES="two\rlines"),
            source(2021, "20 Spruce St", ent="2017-04-04", permit="2021-05-09", DEM_DES_UNITS="4"),
            source(2022, "30 Oak St", permit="2022-05-09", DEM_DES_UNITS="2", NO_ENTITLEMENTS="0",
                   ENT_APPROVE_DT1="2022-04-02", VLOW_INCOME_DR="3"),
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "out"
            p = root / "prefilter.csv"
            verify = root / "verify.csv"
            engine.write_prefilter(prefilter, p)
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                engine.write_outputs(result, output)
            self.assertEqual(set(path.name for path in output.iterdir()),
                             {"tablea2_cleaned_parsefilter_repair.csv", "possible_typos.csv", "cleaning_summary.csv"})
            self.assertFalse(verify.exists())
            self.assertIn("rows_written_cleaned=4", stdout.getvalue())
            engine.write_outputs(result, output, verify_log=verify)
            cleaned = read_rows(output / "tablea2_cleaned_parsefilter_repair.csv")
            log = read_rows(verify)
            # S4-1: the source columns in source order, then the running-total provenance columns
            self.assertEqual(list(cleaned[0]), [*SOURCE_COLUMNS, *engine.PROVENANCE_COLUMNS])
            self.assertEqual(len(SOURCE_COLUMNS), 69)
            self.assertEqual([(r["STREET_ADDRESS"], r["YEAR"]) for r in cleaned],
                             [("20 Spruce St", "2021"), ("30 Oak St", "2022"),
                              ("10 Pine St", "2023"), ("10 Pine St", "2024")])
            self.assert_tiers(cleaned)
            self.assertEqual(cleaned[1]["ENT_APPROVE_DT1"], "2022-04-02")
            self.assert_demolition(read_rows(p), cleaned, log)
            self.assertEqual([r["DEM_DES_UNITS"] for r in cleaned], ["4", "2", "0", "0"])
            self.assertEqual([r["EXTR_LOW_INCOME_UNITS"] for r in cleaned[2:]], ["1", "1"])
            self.assertEqual(cleaned[2]["NOTES"], "two\rlines")
            for event, actual in zip([r for r in log if r["action"] == "stage_relocated"], cleaned[2:]):
                _, date, count = engine.STAGES[event["stage"]]
                original = read_rows(p)[int(event["src"]) - 1]
                self.assertEqual(actual[date], event["stage_date"])
                self.assertEqual(actual[count], event["stage_count"])
                for tier in engine.stage_tier_cols(actual)[engine.STAGES[event["stage"]][0]]:
                    self.assertEqual(actual[tier], original[tier])
                self.assertEqual(actual["YEAR"], event["destination_year"])
                self.assertEqual(actual["STREET_ADDRESS"], event["STREET_ADDRESS"])
            self.assertEqual(len({(r["src"], r["stage"], r["action"]) for r in log}), len(log))
            self.assertEqual({r["action"] for r in log}, {"row_removed", "stage_blanked", "stage_relocated"})
            for event in log:
                self.assertEqual(event["filing_year"], read_rows(p)[int(event["src"]) - 1]["YEAR"])
            bad_tiers = [dict(r) for r in cleaned]
            bad_tiers[0]["VLOW_INCOME_DR"] = "1"
            with self.assertRaises(AssertionError):
                self.assert_tiers(bad_tiers)
            bad_demolition = [dict(r) for r in cleaned]
            bad_demolition[-1]["DEM_DES_UNITS"] = "3"
            with self.assertRaises(AssertionError):
                self.assert_demolition(read_rows(p), bad_demolition, log)

    def test_t6_r2_records_every_discarded_stage_as_entered(self):
        first = source(2025, "12 Main St", ent="2025-04-06", permit="2025-04-06")
        second = {**first, "BP_ISSUE_DT1": "2025-08-19"}
        _, result = prepare([first, second])
        changes = [r for r in result.verification if r["action"] == "row_deduplicated"]
        self.assertEqual([(r["src"], r["stage"], r["stage_date"], r["stage_count"], r["related_src"])
                          for r in changes],
                         [(2, "entitlement", "2025-04-06", "1", 1), (2, "permit", "2025-08-19", "1", 1)])
        self.assertEqual({r["rule"] for r in changes}, {"same_filing_one_date"})

    def test_t6_dated_interpretations_undated_and_exact_apn_typos(self):
        hughson = next(e for e in engine.load_date_corrections() if e["JURIS_NAME"] == "HUGHSON")
        row = source(hughson["YEAR"], hughson["STREET_ADDRESS"], ent=hughson["date_as_entered"],
                     permit="2021-09-07")
        row.update({name: value for name, value in hughson.items() if name in row})
        dated = source(2024, "62 Main St", ent="2024-11-06")
        undated = {**dated, "YEAR": "2025", "ENT_APPROVE_DT1": ""}
        isolated = source(2025, "94 Main St", APN=" 1.05739e+12 ", PRIOR_APN="1.134E+11",
                          NO_ENTITLEMENTS="1", VLOW_INCOME_DR="1")
        valid_codes = source(2025, "95 Main St", permit="2025-03-01", APN="AB-123", PRIOR_APN="125A")
        invalid_filing = source(2030, "96 Main St", permit="2025-03-01", APN="1E+12")
        workbook = {"kind": "workbook_date_differs", "stage": "permit", "value_as_entered": "2025-03-01",
                    "interpreted_value": "2025-04-02", "source": 5, "reason": "Original workbook"}
        _, result = prepare([row, dated, undated, isolated, valid_codes, invalid_filing],
                            corrections=[hughson], invalid_sources=[6], workbook_typos=[workbook])
        self.assertEqual(list(result.cleaned["STREET_ADDRESS"]), ["62 Main St", "94 Main St", "95 Main St",
                                                                  row["STREET_ADDRESS"]])
        self.assertEqual(result.cleaned.iloc[3]["BP_ISSUE_DT1"], "2021-09-07")
        self.assertEqual(result.cleaned.iloc[3]["YEAR"], "2021")
        self.assertTrue(pd.isna(result.cleaned.iloc[3]["ENT_APPROVE_DT1"]))
        self.assertEqual(result.cleaned.iloc[1]["APN"], " 1.05739e+12 ")
        self.assertEqual(result.cleaned.iloc[1]["PRIOR_APN"], "1.134E+11")
        by_kind = Counter(r["kind"] for r in result.typos)
        self.assertEqual(by_kind, {"date_interpreted": 1, "undated_positive_count": 2,
                                   "apn_exponent_format": 3, "workbook_date_differs": 1})
        parcel_typos = [r for r in result.typos if r["kind"] == "apn_exponent_format"]
        self.assertEqual({(r["source"], r["value_as_entered"], r["stage"], r["interpreted_value"])
                          for r in parcel_typos}, {(4, " 1.05739e+12 ", "", ""), (4, "1.134E+11", "", ""),
                                                   (6, "1E+12", "", "")})
        self.assertIn("PRIOR_APN", next(r["reason"] for r in parcel_typos if r["value_as_entered"] == "1.134E+11"))
        self.assertEqual({r["interpreted_value"] for r in result.typos if r["kind"] == "undated_positive_count"},
                         {"deduplicated against dated 2024 row", "counted in filing year 2025"})
        date_typo = next(r for r in result.typos if r["kind"] == "date_interpreted")
        self.assertEqual((date_typo["value_as_entered"], date_typo["interpreted_value"], date_typo["reason"]),
                         (hughson["date_as_entered"], hughson["interpreted_date"], hughson["reason"]))
        date_log = next(r for r in result.verification if r["note"].startswith("date_interpreted"))
        for name in ("JURIS_NAME", "CNTY_NAME", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID",
                     "PROJECT_NAME", "UNIT_CAT", "TENURE"):
            self.assertEqual(date_log[name], row[name])
        self.assertEqual((date_log["filing_year"], date_log["stage_date"], date_log["stage_count"]),
                         (row["YEAR"], hughson["date_as_entered"], "1"))
        self.assertIn(("row_removed", "invalid_filing_year", "permit", 6),
                      {(r["action"], r["rule"], r["stage"], r["src"]) for r in result.verification})
        self.assertIn(("stage_blanked", "out_of_window", hughson["date_as_entered"]),
                      {(r["action"], r["rule"], r["stage_date"]) for r in result.verification})
        self.assertTrue(any("undated_counted_in_filing_year" in r["note"] for r in result.verification))

    def test_t6_readback_catches_a_truncated_output(self):
        _, result = prepare([source(2025, "12 Main St", ent="2025-04-06")])
        original = pd.DataFrame.to_csv

        def truncate(data, path, **kwargs):
            original(data.iloc[:0], path, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(pd.DataFrame, "to_csv", truncate):
            with self.assertRaisesRegex(ValueError, "rows_written_cleaned"):
                engine.write_outputs(result, Path(directory))

    def test_t6_notes_follow_approved_stage_and_keep_other_copy_in_log(self):
        root = Path(__file__).resolve().parents[1]
        entries = json.loads((root / "data-cleanup/reference/disambiguation_cases.json").read_text())
        cases = [next(e for e in entries if e["case"]["street_address"].startswith("1095 ROLLINS")),
                 next(e for e in entries if e["juris"] == "WOODLAND" and e["verdict"] == "two_units")]
        for entry in cases:
            with self.subTest(jurisdiction=entry["juris"]):
                rows = []
                for side in (entry["case"], entry["partner"]):
                    row = source(side["filing_year"], side["street_address"], permit=side["stage_date"],
                                 JURIS_NAME=entry["juris"], JURS_TRACKING_ID=side["jurs_tracking_id"],
                                 APN=side["apn"], NOTES=side["notes"], PROJECT_NAME=side["project_name"],
                                 UNIT_CAT=side["unit_cat"], TENURE=side["tenure"],
                                 NO_BUILDING_PERMITS=side["stage_count"], BP_VLOW_INCOME_DR=side["stage_count"])
                    rows.append(row)
                _, result = prepare(rows)
                notes = list(result.cleaned["NOTES"])
                if entry["verdict"] == "two_units":
                    self.assertCountEqual(notes, [row["NOTES"] for row in rows])
                    self.assertTrue(any(r["action"] == "record_flagged" and r["rule"] == "two_units"
                                        for r in result.verification))
                else:
                    survivor = min(rows, key=lambda row: row["YEAR"])
                    other = next(row for row in rows if row is not survivor)
                    self.assertEqual(notes, [survivor["NOTES"] + " | " + other["NOTES"]])
                    self.assertTrue(any("one_unit_concat_notes" in r["note"]
                                        and other["NOTES"] in r["note"] for r in result.verification))

        kept = source(2020, "78 Palm St", ent="2020-05-01")
        copy = {**kept, "YEAR": "2021", "NOTES": "Note from the other filing"}
        _, result = prepare([kept, copy])
        self.assertEqual(list(result.cleaned["NOTES"]), [""])
        self.assertTrue(any(r["action"] == "stage_blanked" and copy["NOTES"] in r["note"]
                            for r in result.verification))

        maywood = [entry for entry in entries if entry["juris"] == "MAYWOOD"
                   and entry["case"]["street_address"] == "4303 E. 52ND ST."]
        self.assertEqual({(e["stage"], e["verdict"]) for e in maywood}, {
            (stage, verdict) for stage in ("entitlement", "permit")
            for verdict in ("two_units", "one_unit_concat_notes")
        })
        rows = {}
        for entry in maywood:
            prefix, date_col, count_col = engine.STAGES[entry["stage"]]
            for side in ("case", "partner"):
                filed = entry[side]
                identity = tuple((name, value) for name, value in sorted(filed.items())
                                 if name not in {"stage_date", "stage_count"})
                if identity not in rows:
                    rows[identity] = source(
                        filed["filing_year"], filed["street_address"], JURIS_NAME="MAYWOOD",
                        JURS_TRACKING_ID=filed["jurs_tracking_id"], APN=filed["apn"], NOTES=filed["notes"],
                        PROJECT_NAME=filed["project_name"], UNIT_CAT=filed["unit_cat"], TENURE=filed["tenure"],
                    )
                row = rows[identity]
                row[date_col] = filed["stage_date"]
                row[count_col] = row[prefix + "VLOW_INCOME_DR"] = filed["stage_count"]
        self.assertEqual(len(rows), 3)
        _, result = prepare(list(rows.values()))
        concat = next(e for e in maywood if e["verdict"] == "one_unit_concat_notes")
        separate = next(e for e in maywood if e["verdict"] == "two_units")
        combined_note = concat["partner"]["notes"] + " | " + concat["case"]["notes"]
        adu_note = separate["case"]["notes"]
        fields = ["YEAR", "NO_ENTITLEMENTS", "NO_BUILDING_PERMITS", "NOTES"]
        self.assertEqual(list(result.cleaned[fields].fillna("").itertuples(index=False, name=None)), [
            ("2020", "1", "1", combined_note),
            ("2020", "1", "", adu_note),
            ("2020", "", "1", adu_note),
        ])
        self.assertEqual({r["stage"] for r in result.verification
                          if r["action"] == "record_flagged" and "one_unit_concat_notes" in r["note"]},
                         {""})  # C6-17 (Revision 114): the flag is row level only
