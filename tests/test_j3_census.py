"""S4 task 3 (ruling rule 3): in the project-number census a letters-only prefix difference is a different series, so
`ADU24-0003` at 1141 Whipple Ave and `JDU24-0003` at 839 Blandford Blvd (Redwood City, records 688390, 561883,
735804) are not one project number, and each record's permit reads as present."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data-cleanup"))
import tablea2_parsefilter_repair as identity  # noqa: E402


def rec(year, address, apn, tracking):
    return {"JURIS_NAME": "REDWOOD CITY", "CNTY_NAME": "San Mateo", "YEAR": str(year), "STREET_ADDRESS": address,
            "APN": apn, "PRIOR_APN": "", "JURS_TRACKING_ID": tracking, "PROJECT_NAME": "", "UNIT_CAT": "ADU",
            "TENURE": "Renter", "NOTES": ""}


class J3CensusTests(unittest.TestCase):
    def test_different_prefixes_at_two_addresses_are_not_a_project_number(self):
        records = [rec(2024, "839 BLANDFORD BLVD", "52042070", "JDU24-0003"),
                   rec(2025, "1141 WHIPPLE AVE", "52182210", "ADU24-0003"),
                   rec(2025, "839 BLANDFORD BLVD", "52042070", "JDU24-0003")]
        ctx = identity.build_context(records)
        for r in records:
            self.assertTrue(identity.permit_key(r["JURS_TRACKING_ID"], ctx.projects_of(r)), r["STREET_ADDRESS"])

    def test_control_the_same_id_at_two_addresses_is_still_a_project_number(self):
        records = [rec(2025, "839 BLANDFORD BLVD", "52042070", "ADU24-0003"),
                   rec(2025, "1141 WHIPPLE AVE", "52182210", "ADU24-0003")]
        ctx = identity.build_context(records)
        self.assertFalse(identity.permit_key("ADU24-0003", ctx.projects_of(records[0])))


if __name__ == "__main__":
    unittest.main()
