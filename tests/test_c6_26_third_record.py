"""S4 task 4 (rule 3 guard): two records whose permit ids are one character apart are one home only when no filing
holds, at that address, a third record whose id is one character from either. Indian Wells 46235 Amethyst Dr:
`B00-015-604` (285359, 2019) and `B00-015-606` (210874, 2021) are two homes, because 402045 (2020) holds `-605`."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data-cleanup"))
import tablea2_parsefilter_repair as identity  # noqa: E402


def rec(year, tracking, bp="", co=""):
    return {"JURIS_NAME": "INDIAN WELLS", "CNTY_NAME": "Riverside", "YEAR": str(year),
            "STREET_ADDRESS": "46235  Amethyst Drive", "APN": "623-222-023", "PRIOR_APN": "", "JURS_TRACKING_ID": tracking,
            "PROJECT_NAME": "", "UNIT_CAT": "SFD", "TENURE": "Owner", "NOTES": "",
            "BP_ISSUE_DT1": bp, "NO_BUILDING_PERMITS": "1" if bp else "0",
            "ENT_APPROVE_DT1": "", "NO_ENTITLEMENTS": "0",
            "CO_ISSUE_DT1": co, "NO_OTHER_FORMS_OF_READINESS": "1" if co else "0"}


class C626ThirdRecordTests(unittest.TestCase):
    def test_a_run_of_three_permits_at_one_address_is_separate_homes(self):
        records = [rec(2021, "B00-015-606", "2019-06-04", "2021-02-08"), rec(2019, "B00-015-604", "2019-06-04"),
                   rec(2020, "B00-015-604", co="2020-12-22"), rec(2020, "B00-015-605", co="2020-12-22")]
        ctx = identity.build_context(records)
        self.assertFalse(identity._permit_one_char_apart(
            identity.permit_key("B00-015-606"), identity.permit_key("B00-015-604"), ctx, records[0], records[1]))

    def test_control_without_the_third_record_the_pair_is_one_char_apart(self):
        records = [rec(2021, "B00-015-606", "2019-06-04", "2021-02-08"), rec(2019, "B00-015-604", "2019-06-04")]
        ctx = identity.build_context(records)
        self.assertTrue(identity._permit_one_char_apart(
            identity.permit_key("B00-015-606"), identity.permit_key("B00-015-604"), ctx, records[0], records[1]))


if __name__ == "__main__":
    unittest.main()
