"""Phase 2: the 69-column export, 2025, the VLI+ tiers (proposal T2.1 to T2.7)."""
import contextlib
import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("export_2025_cleaner", REPO / "data-cleanup/tablea2_parsefilter_repair.py")
cleaner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleaner)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()

NEW_EXPORT_PATH = REPO / "tablea2.csv"
NEW_EXPORT_SHA256 = "a90e8f5bfbac253eca43c7ec98db25095c5ffa8ac9b59529042a6377886f2a5e"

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


class NewExportFileTests(unittest.TestCase):
    def test_new_export_is_the_pinned_file(self):
        """§10.1 failure caught: the asserted behavior “new export is the pinned file” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case.

A missing file fails here; it is never skipped."""
        self.assertEqual(sha256_file(NEW_EXPORT_PATH), NEW_EXPORT_SHA256)


class ZeroRowDiagnosticTests(unittest.TestCase):
    def test_zero_row_diagnostics_have_header(self):
        """An empty result still has the three published CSV schemas. The edge-case table is read whatever the export
        holds: `edge_decision_matrix.csv` has one row per record of `edge_cases.json`, and `cleaning_summary.csv` follows
        its header with the table's own rows (`edge_case_summary`)."""
        import csv

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tablea2.csv").write_text(text69([]), encoding="utf-8")
            out = root / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                cleaner.run_repair(root, out)
            engine = cleaner
            cases = engine.load_edge_cases()
            summary = [[str(row[column]) for column in engine.SUMMARY_COLUMNS] for row in engine.edge_case_summary(cases)]
            expected = {
                "tablea2_cleaned_parsefilter_repair.csv": [list([*HEADER69, *cleaner.PROVENANCE_COLUMNS])],
                "possible_typos.csv": [list(engine.TYPO_COLUMNS)],
                "cleaning_summary.csv": [list(engine.SUMMARY_COLUMNS), *summary],
            }
            self.assertEqual({path.name for path in out.iterdir()}, {*expected, "edge_decision_matrix.csv"})
            for name, rows in expected.items():
                with (out / name).open(newline="", encoding="utf-8") as stream:
                    self.assertEqual(list(csv.reader(stream)), rows, name)
            with (out / "edge_decision_matrix.csv").open(newline="", encoding="utf-8") as stream:
                matrix = list(csv.reader(stream))
            self.assertEqual(matrix[0], list(engine.EDGE_MATRIX_COLUMNS))
            self.assertEqual(len(matrix) - 1, sum(len(case["records"]) for case in cases))


class YearTests(unittest.TestCase):
    def test_2025_rows_kept(self):
        """Three unrelated filings dated in 2025 remain in the output."""
        frame = pd.DataFrame({"YEAR": ["2025"] * 3, "JURIS_NAME": ["A", "B", "C"],
                              "NO_BUILDING_PERMITS": ["1"] * 3, "BP_ISSUE_DT1": ["2025-04-03"] * 3})
        kept, (verification, _) = cleaner.apply_stage_rules(frame)
        self.assertEqual(list(kept["JURIS_NAME"]), ["A", "B", "C"])
        self.assertEqual(list(kept["YEAR"]), ["2025"] * 3)
        self.assertEqual(verification, [])


class TierColumnTests(unittest.TestCase):
    def test_new_header_includes_the_four_entitlement_front_tiers(self):
        """§10.1 failure caught: the asserted behavior “new header includes the four entitlement front tiers” regresses; Diego, who publishes the 2025 cleaned CSV and its counts, could receive an incorrect result for that case."""
        self.assertTrue(set(NEW_TIER_COLUMNS) <= set(cleaner._layout_count_cols(HEADER69)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.csv"
            path.write_text(text69([row69(ACUTELY_LOW_INCOME_DR="3", EXTREMELY_LOW_INCOME_NDR="2",
                                          BP_ACUTELY_LOW_INCOME_DR="1")]), encoding="utf-8")
            df = cleaner.load_records(path)
        for col in NEW_TIER_COLUMNS:
            self.assertEqual(str(df[col].dtype), "Int64", col)
        self.assertEqual(df["ACUTELY_LOW_INCOME_DR"].iloc[0], 3)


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


if __name__ == "__main__":
    unittest.main()
