"""The Roseville edge case (old id Q-0751; Roseville, 2700 N Hayden Pkwy, record 697007): the rule 12 running total reaches the
cleaned output.

The 2025 row enters buildings 2-12 as one completion of 330 homes; buildings 2 and 3 (60 homes) were counted in
2024, so the settled case publishes 270 and moves the 330 to NO_OTHER_FORMS_OF_READINESS_FILED, with the tiers
33 / 48 / 185 / 0 / 4 (the 15 moderate homes of the 2024 rows taken from the low tier). The row below is the
raw record 697007 from the archived pre-filter frame (archive/evidence-2026-12-02/s4_task1/engine_run15/prefilter.csv),
copied as literals. The edge case is read from the repository's reference/edge_cases.json and written alone to a
scratch file with the record's row key set to this frame's row: the case's other records are rows this one-record
frame does not hold, and the shipped key names the full export's row, whose other columns this frame does not carry."""
import json
from pathlib import Path
from runpy import run_path
import tempfile
import unittest

import pandas as pd
import pyarrow as pa

helpers = run_path(str(Path(__file__).with_name("test_materialize.py")))
engine, source, SOURCE_COLUMNS = (helpers[name] for name in ("engine", "source", "SOURCE_COLUMNS"))

RECORD_697007 = {
    "JURIS_NAME": "ROSEVILLE",
    "CNTY_NAME": "Placer",
    "APN": "492-012-091-000",
    "PROJECT_NAME": "Bldg. 2-12 Fiddyment Ranch Apartment building "
                    "(BD22-2818, BD22-6358 - BD22-6369 reviewed & approved under this record.)",
    "JURS_TRACKING_ID": "BD22-2818,BD22-6359, BD22-6360, BD22-6361, BD22-6362, BD22-6363, BD22-6364, "
                        "BD22-6365, BD22-6366, BD22-6367, BD22-6368",
    "UNIT_CAT": "5+",
    "TENURE": "Renter",
    "CO_ACUTELY_LOW_INCOME_DR": "0", "CO_ACUTELY_LOW_INCOME_NDR": "0",
    "CO_EXTREMELY_LOW_INCOME_DR": "33", "CO_EXTREMELY_LOW_INCOME_NDR": "0",
    "CO_VLOW_INCOME_DR": "66", "CO_VLOW_INCOME_NDR": "0",
    "CO_LOW_INCOME_DR": "227", "CO_LOW_INCOME_NDR": "0",
    "CO_MOD_INCOME_DR": "0", "CO_MOD_INCOME_NDR": "0",
    "CO_ABOVE_MOD_INCOME": "4",
    "NO_OTHER_FORMS_OF_READINESS": "330",
}
CASE_FILE = Path(engine.EDGE_CASES_PATH)
CO_TIERS = {"CO_EXTREMELY_LOW_INCOME_DR": 33, "CO_VLOW_INCOME_DR": 48, "CO_LOW_INCOME_DR": 185,
            "CO_MOD_INCOME_DR": 0, "CO_ABOVE_MOD_INCOME": 4}


class RosevilleRunningTotalTests(unittest.TestCase):
    def test_51c_publishes_270_and_files_330(self):
        row = source(2025, "2700 N HAYDEN PW, BLDG, CA 2-12", completion="2025-03-18", **RECORD_697007)
        frame = pd.DataFrame([row], columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        # the loader's whole-number columns, as the engine receives them
        frame = engine._arrow_frame(engine._whole_number_table(pa.Table.from_pandas(frame, preserve_index=False),
                                                               SOURCE_COLUMNS))
        case, = [c for c in json.loads(CASE_FILE.read_text(encoding="utf-8"))["edge_cases"] if "Q-0751" in c["old_ids"]]
        # a record is named by its row's content; here the one record is this frame's row
        here, = [r for r in case["records"] if "filed_count" in r]  # record 697007, the running total
        case["records"] = [{**here, "row_key": engine.row_keys(frame)[0], "copy": 1}]
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "cases.json"
            path.write_text(json.dumps({"edge_cases": [case]}), encoding="utf-8")
            cleaned, _ = engine.apply_stage_rules(frame, edge_cases=path)
        self.assertEqual(len(cleaned), 1)
        out = cleaned.iloc[0]
        self.assertEqual(int(out["NO_OTHER_FORMS_OF_READINESS"]), 270)
        self.assertEqual(int(out["NO_OTHER_FORMS_OF_READINESS_FILED"]), 330)
        self.assertEqual(out["CASE_ID"], case["id"])
        for column, expected in CO_TIERS.items():
            self.assertEqual(int(out[column]), expected, column)
        self.assertEqual(sum(int(out[c]) for c in engine.stage_tier_cols(cleaned.columns)["CO_"]), 270)


if __name__ == "__main__":
    unittest.main()
