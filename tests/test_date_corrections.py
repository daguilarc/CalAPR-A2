"""Shipped checks for data-cleanup/reference/date_corrections.json (T0d-7).

The file is built by archive/evidence-2026-11-25/t0d/convert_date_corrections.py (not shipped, reads archive/ and tablea2.csv).
These checks read only the JSON. There is no date loader module, so the test reads the JSON directly.
"""
import datetime
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
JSON_PATH = ROOT / "data-cleanup/reference/date_corrections.json"

FIELDS = {
    "JURIS_NAME", "CNTY_NAME", "YEAR", "APN", "STREET_ADDRESS", "JURS_TRACKING_ID",
    "PROJECT_NAME", "UNIT_CAT", "TENURE", "stage", "date_as_entered", "interpreted_date",
    "reason", "source",
}
STAGES = {"entitlement", "permit", "completion"}
# The four entries whose interpreted year is not the filing year: (JURIS_NAME, stage, interpreted_date).
# Ruled by the coordinator: Diego approved these dates, so the data is right and the earlier "2" was a miscount.
OFF_YEAR = {
    ("HUGHSON", "entitlement", "2017-11-27"),
    ("PLACENTIA", "entitlement", "2018-07-10"),
    ("ROCKLIN", "completion", "2019-02-06"),
    ("WILLIAMS", "entitlement", "2017-08-28"),  # not Diego's: settled by precedent under HL (rulings WD3, 2026-12-07)
}


def check_t0d7(entries):
    """T0d-7 assertions. Raises AssertionError naming the failing condition."""
    assert len(entries) == 23, "entry count is %d, expected 23" % len(entries)
    for e in entries:
        assert set(e) == FIELDS, "fields differ for %r: %r" % (e.get("JURIS_NAME"), sorted(set(e) ^ FIELDS))
        assert e["stage"] in STAGES, "stage not canonical: %r" % e["stage"]
        assert e["reason"].strip(), "empty reason for %r" % e["JURIS_NAME"]
        assert e["source"].strip(), "empty source for %r" % e["JURIS_NAME"]
        datetime.date.fromisoformat(e["interpreted_date"])
        datetime.date.fromisoformat(e["date_as_entered"])
    same_year = [e for e in entries if e["interpreted_date"][:4] == e["YEAR"]]
    off_year = {
        (e["JURIS_NAME"], e["stage"], e["interpreted_date"])
        for e in entries if e["interpreted_date"][:4] != e["YEAR"]
    }
    assert len(same_year) == 19, "interpreted year equals filing year in %d entries, expected 19" % len(same_year)
    assert off_year == OFF_YEAR, "off-year entries are %r" % sorted(off_year)


def read_entries(path=JSON_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class DateCorrectionsTest(unittest.TestCase):
    def test_t0d7_date_corrections(self):
        """T0d-7: 23 entries, 19 interpreted in the filing year, the 4 named off-year entries, non-empty reason and source."""
        check_t0d7(read_entries())


if __name__ == "__main__":
    unittest.main()
