"""Raises of the case-file matchers that no other test reaches: a `stage_counts` or `each_row_counts` entry of
`data-cleanup/reference/disambiguation_cases.json` that does not fit the records must stop the cleaner, not pass.
Reader: whoever rewrites the cleaner and needs to know these two ValueErrors are still raised.

Each test calls the real function on a one-record frame and one entry built here by hand.

Run against another engine copy with CASE_FILE_RAISES_DATA_CLEANUP=<dir holding tablea2_parsefilter_repair.py, reference/>.
"""
import importlib.util
import os
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("CASE_FILE_RAISES_DATA_CLEANUP", REPO / "data-cleanup"))
_spec = importlib.util.spec_from_file_location("case_file_raises_engine", DATA / "tablea2_parsefilter_repair.py")
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)

RECORD = {"JURIS_NAME": "TESTVILLE", "CNTY_NAME": "TEST", "YEAR": "2020", "STREET_ADDRESS": "1 MAIN ST", "APN": "111",
          "JURS_TRACKING_ID": "T1", "PROJECT_NAME": "", "UNIT_CAT": "SF", "TENURE": "", "NOTES": "",
          "BP_ISSUE_DT1": "2020-01-02", "NO_BUILDING_PERMITS": "3"}
SIDE = {"filing_year": "2020", "street_address": "1 MAIN ST", "apn": "111", "jurs_tracking_id": "T1", "project_name": "",
        "unit_cat": "SF", "tenure": "", "stage_date": "2020-01-02", "stage_count": "3", "notes": ""}


def one_record_frame():
    return pd.DataFrame([RECORD], dtype="string")


class CaseFileRaiseTests(unittest.TestCase):
    def test_stage_counts_src_not_among_matched_records_raises(self):
        # the side's raw values match the one record (position 1); its `src` names position 2
        entry = {"juris": "TESTVILLE", "stage": "permit", "case_id": "X", "source": "hand", "rows": [{**SIDE, "src": 2, "counted": 3}]}
        with self.assertRaisesRegex(ValueError, r"stage_counts src 2 is not among the 1 matched records"):
            engine.match_stage_counts(one_record_frame(), [entry])

    def test_each_row_counts_wrong_record_count_raises(self):
        # exactly one record equals the site; the entry says two
        site = {f: SIDE[f] for f in engine.SITE_FIELDS}
        entry = {"juris": "TESTVILLE", "stage": "permit", "rows": 2, "site": site, "reason": "r", "source": "hand"}
        with self.assertRaisesRegex(ValueError, r"each_row_counts matches 1 records, not 2"):
            engine.match_each_row_counts(one_record_frame(), [entry])


if __name__ == "__main__":
    unittest.main()
