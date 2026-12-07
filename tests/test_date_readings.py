"""Shipped checks for the `date-reading` edge cases of data-cleanup/reference/edge_cases.json (T0d-7, RF1).

The 23 reviewed date readings were `date_corrections.json` (built by archive/evidence-2026-11-25/t0d/convert_date_corrections.py,
not shipped); each is now an edge case of its own kind, one record naming its row by `row_key`/`copy`. The filing year
of each row is read from the export, resolved with the cleaner's own `resolve_edge_cases`.
"""
import datetime
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("cleaner", ROOT / "data-cleanup/tablea2_parsefilter_repair.py")
cleaner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleaner)

FIELDS = {"row_key", "copy", "stage", "date_as_entered", "interpreted_date",
          "jurisdiction", "street_address", "apn", "tracking_id", "project_name"}
STAGES = {"entitlement", "permit", "completion"}
# The four readings whose year is not the filing year: (jurisdiction, stage, interpreted_date).
# Ruled by the coordinator: Diego approved these dates, so the data is right and the earlier "2" was a miscount.
OFF_YEAR = {
    ("HUGHSON", "entitlement", "2017-11-27"),
    ("PLACENTIA", "entitlement", "2018-07-10"),
    ("ROCKLIN", "completion", "2019-02-06"),
    ("WILLIAMS", "entitlement", "2017-08-28"),  # not Diego's: settled by precedent under HL (rulings WD3, 2026-12-07)
}


def check_t0d7(cases, filing_year):
    """T0d-7 assertions over the resolved date-reading `cases`; `filing_year(src)` is the YEAR of a row of the export."""
    assert len(cases) == 23, "date-reading count is %d, expected 23" % len(cases)
    for case in cases:
        (r,) = case["records"]
        assert set(r) - {"src"} == FIELDS, "fields differ for %r: %r" % (r.get("jurisdiction"), sorted(set(r) ^ FIELDS))
        assert r["stage"] in STAGES, "stage not canonical: %r" % r["stage"]
        assert case["decision"].strip(), "empty reason for %r" % r["jurisdiction"]
        assert case["evidence"].strip(), "empty source for %r" % r["jurisdiction"]
        datetime.date.fromisoformat(r["interpreted_date"])
        datetime.date.fromisoformat(r["date_as_entered"])
    off_year = {(c["records"][0]["jurisdiction"], c["records"][0]["stage"], c["records"][0]["interpreted_date"])
                for c in cases if c["records"][0]["interpreted_date"][:4] != str(filing_year(c["records"][0]["src"]))}
    assert len(cases) - len(off_year) == 19, "interpreted year equals filing year in %d, expected 19" % (len(cases) - len(off_year))
    assert off_year == OFF_YEAR, "off-year readings are %r" % sorted(off_year)


class DateReadingsTest(unittest.TestCase):
    def test_t0d7_date_readings(self):
        """T0d-7: 23 date-reading edge cases, 19 read in the filing year, the 4 named off-year readings, non-empty reason
        and source; each names a row the export holds and the date as entered that row holds."""
        frame = cleaner.load_records(ROOT / "tablea2.csv")
        cases = [c for c in cleaner.resolve_edge_cases(cleaner.load_edge_cases(), frame)
                 if c["category"] == cleaner.DATE_READING]
        check_t0d7(cases, lambda src: cleaner._norm_key("YEAR", frame["YEAR"].iat[src - 1]))
        for reading in cleaner.date_readings(cases):
            date_col = cleaner.STAGES[reading["stage"]][1]
            self.assertEqual(cleaner._text_raw(frame[date_col].iat[reading["src"] - 1]), reading["date_as_entered"])


if __name__ == "__main__":
    unittest.main()
