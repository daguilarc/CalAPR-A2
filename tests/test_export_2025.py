"""Phase 2: the 69-column export, 2025, the VLI+ tiers (proposal T2.1 to T2.7)."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import test_repair_swallow_dedup as base
import test_vectorized_repair as vec

REPO = base.REPO
cleaner = base.cleaner

NEW_EXPORT_PATH = REPO / "tablea2.csv"
NEW_EXPORT_SHA256 = "a90e8f5bfbac253eca43c7ec98db25095c5ffa8ac9b59529042a6377886f2a5e"

class NewExportFileTests(unittest.TestCase):
    def test_new_export_is_the_pinned_file(self):
        """§10.1 failure caught: the asserted behavior “new export is the pinned file” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case.

A missing file fails here; it is never skipped."""
        self.assertEqual(base.sha256_file(NEW_EXPORT_PATH), NEW_EXPORT_SHA256)


class ZeroRowDiagnosticTests(unittest.TestCase):
    def test_zero_row_diagnostics_have_header(self):
        """An empty result still has the three published CSV schemas."""
        import csv

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tablea2.csv").write_text(base.to_text([]), encoding="utf-8")
            out = root / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                cleaner.run_repair(root, out)
            engine = cleaner
            expected = {
                "tablea2_cleaned_parsefilter_repair.csv": base.HEADER,
                "possible_typos.csv": engine.TYPO_COLUMNS,
                "cleaning_summary.csv": engine.SUMMARY_COLUMNS,
            }
            self.assertEqual({path.name for path in out.iterdir()}, set(expected))
            for name, columns in expected.items():
                with (out / name).open(newline="", encoding="utf-8") as stream:
                    self.assertEqual(list(csv.reader(stream)), [list(columns)], name)


class YearTests(unittest.TestCase):
    def test_2025_rows_kept(self):
        """Three unrelated filings dated in 2025 remain in the output."""
        frame = pd.DataFrame({"YEAR": ["2025"] * 3, "JURIS_NAME": ["A", "B", "C"],
                              "NO_BUILDING_PERMITS": ["1"] * 3, "BP_ISSUE_DT1": ["2025-04-03"] * 3})
        kept, (verification, _) = cleaner.apply_stage_rules(frame)
        self.assertEqual(list(kept["JURIS_NAME"]), ["A", "B", "C"])
        self.assertEqual(list(kept["YEAR"]), ["2025"] * 3)
        self.assertEqual(verification, [])


HEADER69 = pd.read_csv(NEW_EXPORT_PATH, nrows=0).columns.tolist()
NEW_TIER_COLUMNS = [f"{p}{t}_INCOME_{d}" for p in ("", "BP_", "CO_") for t in ("ACUTELY_LOW", "EXTREMELY_LOW")
                    for d in ("DR", "NDR")]


def row69(**over):
    unknown = set(over) - set(HEADER69)
    assert not unknown, unknown
    base_row = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner")
    base_row.update(over)
    return [base_row.get(c, "") for c in HEADER69]


def text69(rows):
    import csv
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADER69)
    writer.writerows(rows)
    return buf.getvalue()


class TierColumnTests(unittest.TestCase):
    def test_old_header_slice_equals_reference(self):
        """§10.1 failure caught: the asserted behavior “old header slice equals reference” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        self.assertEqual(set(cleaner._layout_count_cols(base.HEADER)), set(vec.reference._layout_count_cols(base.HEADER)))
        self.assertEqual(set(cleaner._whole_number_cols(base.HEADER)), set(vec.reference._whole_number_cols(base.HEADER)))
        self.assertEqual(len(vec.reference._layout_count_cols(base.HEADER)), 24)

    def test_new_header_includes_the_four_entitlement_front_tiers(self):
        """§10.1 failure caught: the asserted behavior “new header includes the four entitlement front tiers” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        self.assertTrue(set(NEW_TIER_COLUMNS) <= set(cleaner._layout_count_cols(HEADER69)))
        df = base.load(text69([row69(ACUTELY_LOW_INCOME_DR="3", EXTREMELY_LOW_INCOME_NDR="2", BP_ACUTELY_LOW_INCOME_DR="1")]))[0]
        for col in NEW_TIER_COLUMNS:
            self.assertEqual(str(df[col].dtype), "Int64", col)
        self.assertEqual(df["ACUTELY_LOW_INCOME_DR"].iloc[0], 3)

    def test_69_column_split_parent_left_unchanged_and_counted(self):
        """§10.1 failure caught: the asserted behavior “69 column split parent left unchanged and counted” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        parent = row69(JURIS_NAME="TOWN", CNTY_NAME="San Diego", YEAR="2018", PRIOR_APN="", APN="P", STREET_ADDRESS="A",
                       PROJECT_NAME="GENESIS")[:7] + ["NULL"] * (len(HEADER69) - 7)
        tail = ['MILLENIA"'] + ["0"] * 62 + ["NULL"] * 6
        self.assertEqual((len(parent), len(tail)), (69, 69))
        df, _, _, counts = base.load(text69([parent, tail]))
        self.assertEqual(len(df), 2)
        self.assertEqual(counts["split_records_rejoined"], 0)
        self.assertEqual(counts["legacy_repair_triggers_skipped"], 2)

    def test_52_column_load_has_no_skip_counter(self):
        """§10.1 failure caught: the asserted behavior “52 column load has no skip counter” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        counts = base.load(base.to_text([base.valid_layout_row(APN="A1")]))[3]
        self.assertNotIn("legacy_repair_triggers_skipped", counts)


STAGE_TOTALS = dict(zip(cleaner.STAGE_PREFIXES, cleaner.PHASE_APR_COLS))


def tier_sum_violation_counts(path, tier_columns_of):
    """{stage total: rows whose total differs from the sum of `tier_columns_of(prefix)`}, read in chunks.

    Blank and NULL cells count as 0. Returns the counts and the number of cells that are neither blank,
    NULL nor a number (so a non-number cannot hide as a 0 unseen)."""
    header = pd.read_csv(path, nrows=0).columns.tolist()
    tiers = {p: tier_columns_of(p) for p in STAGE_TOTALS}
    wanted = sorted({*STAGE_TOTALS.values(), *(c for cols in tiers.values() for c in cols)}, key=header.index)
    bad, other, rows = dict.fromkeys(STAGE_TOTALS.values(), 0), 0, 0
    for chunk in pd.read_csv(path, usecols=wanted, dtype="string[pyarrow]", keep_default_na=False, na_values=[],
                             chunksize=100_000):
        numbers = chunk.apply(lambda col: pd.to_numeric(col, errors="coerce"))
        other += int((numbers.isna() & ~chunk.isin(["", "NULL"])).sum().sum())
        numbers = numbers.fillna(0)
        rows += len(chunk)
        for prefix, total in STAGE_TOTALS.items():
            bad[total] += int((numbers[tiers[prefix]].sum(axis=1) != numbers[total]).sum())
    return bad, other, rows


class TierSumNewExportTests(unittest.TestCase):
    def test_tier_sums_new_export(self):
        """§10.1 failure caught: the asserted behavior “tier sums new export” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case.

m5: each stage total equals the sum of its 11 tier columns on all 927,020 rows."""
        stage_cols = cleaner.stage_tier_cols(HEADER69)
        self.assertTrue(all(len(cols) == 11 for cols in stage_cols.values()))
        bad, other, rows = tier_sum_violation_counts(NEW_EXPORT_PATH, lambda p: stage_cols[p])
        self.assertEqual(rows, 927020)
        self.assertEqual(other, 0)
        self.assertEqual(bad, dict.fromkeys(STAGE_TOTALS.values(), 0))

    def test_old_seven_tiers_do_not_sum_on_the_new_export(self):
        """§10.1 failure caught: the asserted behavior “old seven tiers do not sum on the new export” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case.

Control: with the pre-2022 seven tiers only, the check fails, so the 11-tier pass above is not vacuous."""
        stage_cols = cleaner.stage_tier_cols(HEADER69)
        seven = lambda p: [c for c in stage_cols[p] if "ACUTELY" not in c and "EXTREMELY" not in c]
        bad, _, _ = tier_sum_violation_counts(NEW_EXPORT_PATH, seven)
        self.assertTrue(all(n > 0 for n in bad.values()), bad)


IDENTITY = {"JURIS_NAME": "TOWN", "CNTY_NAME": "Alameda", "YEAR": "2025"}


class WorkbookMappingTests(unittest.TestCase):
    """Ruled 2026-11-20: a field whose header is absent from the source workbook is not written."""

    FORM_2025 = {"A2_1_ID": "T1", "A2_4_aLowDeed": "3", "A2_7_eLowNone": "2", "A2_10_aLowNone": "1", "A2_26_Hist": "Yes - Local"}

    def test_2025_form_row_maps_the_new_fields(self):
        """§10.1 failure caught: the asserted behavior “2025 form row maps the new fields” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        mapped = cleaner.map_a2_row_to_apr_record(self.FORM_2025, IDENTITY)
        self.assertEqual((mapped["ACUTELY_LOW_INCOME_DR"], mapped["BP_EXTREMELY_LOW_INCOME_NDR"],
                          mapped["CO_ACUTELY_LOW_INCOME_NDR"], mapped["HISTORIC_SITES"]), ("3", "2", "1", "Yes - Local"))
        self.assertNotIn("EXTREMELY_LOW_INCOME_DR", mapped)           # this row has no A2_4_eLowDeed field
        control = vec.reference.map_a2_row_to_apr_record(self.FORM_2025, IDENTITY)
        self.assertNotIn("HISTORIC_SITES", control)                  # control: the earlier mapping dropped them

    def test_old_form_row_does_not_blank_new_fields_of_a_69_column_frame(self):
        """§10.1 failure caught: the asserted behavior “old form row does not blank new fields of a 69 column frame” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        old_form_row = {"A2_1_ID": "T1", "A2_4_vLowDeed": "7", "A2_21_Notes": "n"}   # a 2018-2024 workbook row
        mapped = cleaner.map_a2_row_to_apr_record(old_form_row, IDENTITY)
        for col in (*NEW_TIER_COLUMNS, "HISTORIC_SITES"):
            self.assertNotIn(col, mapped, col)
        frame = pd.DataFrame([row69(JURIS_NAME="TOWN", ACUTELY_LOW_INCOME_DR="5", EXTREMELY_LOW_INCOME_NDR="2",
                                    BP_ACUTELY_LOW_INCOME_NDR="4", HISTORIC_SITES="No")], columns=HEADER69)
        for col in (*NEW_TIER_COLUMNS, "VLOW_INCOME_DR"):
            frame[col] = pd.to_numeric(frame[col]).astype("Int64")
        cleaner._apply_mapped_to_df_row(frame, 0, mapped)
        self.assertEqual((frame.at[0, "ACUTELY_LOW_INCOME_DR"], frame.at[0, "EXTREMELY_LOW_INCOME_NDR"],
                          frame.at[0, "BP_ACUTELY_LOW_INCOME_NDR"], frame.at[0, "HISTORIC_SITES"]), (5, 2, 4, "No"))
        self.assertEqual(frame.at[0, "VLOW_INCOME_DR"], 7)           # the field the old form has is written

    def test_form_not_a_submission(self):
        """§10.1 failure caught: the asserted behavior “form not a submission” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case.

Two consumers glob data-cleanup/*.xlsm as submissions; the 2025 blank form must not match."""
        names = {p.name for p in (REPO / "data-cleanup").glob("*.xlsm")}
        self.assertNotIn("hcd-apr-form-cy2018-2025.xlsm", names)
        self.assertTrue((REPO / "data-cleanup/forms/hcd-apr-form-cy2018-2025.xlsm").is_file())


if __name__ == "__main__":
    unittest.main()
