"""S4 task 2 (ruling rule 9, plan 2026-11-30-final-settlements-proposal.md): one home whose stage is held in-year by
two filings with dates in different years counts once: permit and entitlement at the earlier date, completion
at the later date (the certificate-of-occupancy year where the rows show it). The other date is logged as
`duplicate_entry_conflict`. Records-built from Yucaipa 34663 Kadota St (records 43879 and 139224)."""
from pathlib import Path
from runpy import run_path
import unittest

cell_tests = run_path(str(Path(__file__).with_name("test_cell_level.py")))
record, resolve, projected = (cell_tests[name] for name in ("record", "resolve", "projected"))


def yucaipa(filing, address, co_date, notes):
    row = record(address, county="San Bernardino", permit="PR20210001969", apn="0302-451-07", notes=notes)
    row.update(JURIS_NAME="YUCAIPA", YEAR=str(filing), ENT_APPROVE_DT1="", NO_ENTITLEMENTS="0",
               BP_ISSUE_DT1="", NO_BUILDING_PERMITS="0", CO_ISSUE_DT1=co_date, NO_OTHER_FORMS_OF_READINESS="1")
    return row


class S21OnceTests(unittest.TestCase):
    def test_yucaipa_completion_counts_once_at_the_later_date(self):
        rows = [yucaipa(2022, "34663 Kadota St.", "2022-01-18", "ARC submitted for Tract 14429"),
                yucaipa(2023, "34663 KADOTA ST", "2023-01-18", "TR# 14429 / LOT 11 / NEW SFR")]
        cells, actions = resolve(rows)
        counts = projected(cells, actions)
        self.assertEqual(counts.get((2023, "completion")), 1)
        self.assertNotIn((2022, "completion"), counts)
        self.assertEqual(actions[2, "completion"].action, "keep")
        self.assertEqual(actions[1, "completion"].action, "blank")

    def test_permit_counts_once_at_the_earlier_date(self):
        rows = [record("12 MAIN ST", permit="B21-123"), record("12 MAIN ST", permit="B21-123")]
        rows[0].update(YEAR="2021", BP_ISSUE_DT1="2021-05-01", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        rows[1].update(YEAR="2022", BP_ISSUE_DT1="2022-05-01", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        cells, actions = resolve(rows)
        counts = projected(cells, actions)
        self.assertEqual(counts.get((2021, "permit")), 1)
        self.assertNotIn((2022, "permit"), counts)

    def test_same_date_twice_still_counts_once_in_that_year(self):
        rows = [record("12 MAIN ST", permit="B21-123"), record("12 MAIN ST", permit="B21-123")]
        rows[0].update(YEAR="2021", BP_ISSUE_DT1="2021-05-01", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        rows[1].update(YEAR="2022", BP_ISSUE_DT1="2021-05-01", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        cells, actions = resolve(rows)
        self.assertEqual(projected(cells, actions).get((2021, "permit")), 1)

    def test_different_counts_are_not_s2_1(self):
        """rule 9: readings that differ in home count count every row as filed, so a count conflict is untouched."""
        rows = [record("12 MAIN ST", permit="B21-123"), record("12 MAIN ST", permit="B21-123")]
        rows[0].update(YEAR="2021", BP_ISSUE_DT1="2021-05-01", NO_BUILDING_PERMITS="1", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        rows[1].update(YEAR="2022", BP_ISSUE_DT1="2022-05-01", NO_BUILDING_PERMITS="2", ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
        _, actions = resolve(rows)
        self.assertEqual(actions[1, "permit"].action, "keep")
        self.assertEqual(actions[2, "permit"].action, "keep")


if __name__ == "__main__":
    unittest.main()
