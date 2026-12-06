"""Date interpretations and the cell table (T2): `data-cleanup/tablea2_parsefilter_repair.py`.

Reader: Diego, who publishes the cleaned CSV, and the later engine tasks (T3-T7), which read the cell table
built here. Story: a stage counts in the year of its own date (rule 9); 22 entered dates are typos, read under an
interpretation for counting only, and the cell keeps its entered value (Diego, 2026-11-25: log entry errors,
never rewrite them).

Checks: T2-1, T2-2, T2-3, T2-5, T2-6 of the proposal. T2-4 runs in T10; the T2-5 full-input match runs as an
evidence script, not here (no shipped test reads tablea2.csv). The Hughson entry's rule 6 blanking belongs to T6.
"""
import importlib.util
import json
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
DATA = REPO / "data-cleanup"


def path_load(name):
    spec = importlib.util.spec_from_file_location(name, DATA / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


engine = path_load("tablea2_parsefilter_repair")
CORRECTIONS = json.loads((DATA / "reference" / "date_corrections.json").read_text(encoding="utf-8"))

IDENTITY = ["JURIS_NAME", "CNTY_NAME", "YEAR", "APN", "STREET_ADDRESS", "JURS_TRACKING_ID", "PROJECT_NAME",
            "UNIT_CAT", "TENURE"]
STAGE_COLS = {"entitlement": ("ENT_APPROVE_DT1", "NO_ENTITLEMENTS", ""),
              "permit": ("BP_ISSUE_DT1", "NO_BUILDING_PERMITS", "BP_"),
              "completion": ("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS", "CO_")}
TIER_COLS = [p + c for p in ("", "BP_", "CO_") for c in ("VLOW_INCOME_DR", "ABOVE_MOD_INCOME")]
COLUMNS = IDENTITY + [c for d, n, _ in STAGE_COLS.values() for c in (d, n)] + TIER_COLS


def record(year=2021, **stages):
    """One frame row as strings (the cleaner's frame holds text). `stages` maps a stage name to (date, count);
    the stage's tier columns carry the whole count in VLOW_INCOME_DR."""
    row = {c: "" for c in COLUMNS}
    row.update(JURIS_NAME="TESTVILLE", CNTY_NAME="Test", YEAR=str(year), APN="111-222-333",
               STREET_ADDRESS="1 Main St", UNIT_CAT="SFD", TENURE="Owner")
    for stage, (date, count) in stages.items():
        d, n, prefix = STAGE_COLS[stage]
        row[d], row[n] = date, str(count)
        row[prefix + "VLOW_INCOME_DR"] = str(count)
    return row


def frame(*rows):
    return pd.DataFrame(list(rows), columns=COLUMNS)


def entry_for(stage_name):
    return next(e for e in CORRECTIONS if e["JURIS_NAME"] == "SAN FERNANDO") if stage_name == "san_fernando" else \
        next(e for e in CORRECTIONS if e["JURIS_NAME"] == "HUGHSON")


def row_of_entry(entry, **overrides):
    """A frame row carrying exactly the entry's identity columns and entered date (the cell it corrects)."""
    stage = entry["stage"]
    row = record(entry["YEAR"], **{stage: (entry["date_as_entered"], 3)})
    row.update({c: entry[c] for c in IDENTITY})
    row.update(overrides)
    return row


def cells_of(df, corrections=()):
    overrides, log = engine.interpret_dates(df, list(corrections))
    return engine.build_cells(df, overrides), log


class CellTableTests(unittest.TestCase):
    def test_t2_1_cells_are_positive_counts_with_a_readable_date_and_undated_are_returned(self):
        """T2-1: cells equal the (row, stage) pairs with a positive integer count and a readable date; a
        positive count with no readable date is an `undated` cell, returned, never given a date from a permit
        number."""
        df = frame(
            record(2021, entitlement=("2021-02-03", 2), permit=("2021-05-06", 1), completion=("", 4)),
            record(2021, permit=("not a date", 5), completion=("2021-09-09", 0)),
            record(2021, entitlement=("2021-01-01", "2.5"), permit=("2021-01-01", "-3")),
            dict(record(2021, permit=("", 6)), JURS_TRACKING_ID="BP-2019-0042"),
        )
        cells, _ = cells_of(df)
        dated = cells[~cells["undated"]]
        self.assertEqual(sorted(zip(dated["src"], dated["stage"], dated["count"])),
                         [(1, "entitlement", 2), (1, "permit", 1)])
        undated = cells[cells["undated"]]
        self.assertEqual(sorted(zip(undated["src"], undated["stage"], undated["count"], undated["date"])),
                         [(1, "completion", 4, ""), (2, "permit", 5, "not a date"), (4, "permit", 6, "")])
        self.assertTrue(undated["date_year"].isna().all())
        self.assertFalse(undated["in_year"].any() or undated["in_window"].any())
        self.assertEqual(len(cells), 5)

    def test_t2_1_tiers_travel_with_the_cell(self):
        df = frame(record(2021, permit=("2021-05-06", 3)))
        cells, _ = cells_of(df)
        (cell,) = [c for c in cells.itertuples()]
        self.assertEqual(dict(cell.tiers)["BP_VLOW_INCOME_DR"], 3)

    def test_t2_1_a_stage_date_keeps_the_spaces_it_was_entered_with(self):
        """T2-1 (values as entered): a stage date with surrounding spaces is read for its year, and the cell's
        `date` is the text as entered, spaces included."""
        df = frame(record(2021, permit=(" 2021-05-06 ", 1)))
        cells, _ = cells_of(df)
        (cell,) = list(cells.itertuples())
        self.assertEqual(cell.date, " 2021-05-06 ")
        self.assertEqual((cell.date_year, cell.in_year), (2021, True))

    def test_t2_2_in_year_and_in_window(self):
        """T2-2: `in_year` is `date_year == filing_year`, `in_window` is membership in 2018-2025, for dates
        before, equal to and after the filing year and outside the window."""
        dates = ["2020-06-01", "2021-06-01", "2022-06-01", "2017-12-31", "2026-01-01", "2018-01-01", "2025-12-31"]
        df = frame(*[record(2021, permit=(d, 1)) for d in dates])
        cells, _ = cells_of(df)
        got = {r.date: (r.date_year, r.filing_year, r.in_year, r.in_window) for r in cells.itertuples()}
        self.assertEqual(got, {
            "2020-06-01": (2020, 2021, False, True), "2021-06-01": (2021, 2021, True, True),
            "2022-06-01": (2022, 2021, False, True), "2017-12-31": (2017, 2021, False, False),
            "2026-01-01": (2026, 2021, False, False), "2018-01-01": (2018, 2021, False, True),
            "2025-12-31": (2025, 2021, False, True)})

    def test_t2_3_in_year_permit_and_off_year_entitlement_are_two_cells_per_stage(self):
        """T2-3, each stage: an in-year stage and an off-year stage of one row yield two cells, in_year true
        and false."""
        names = list(STAGE_COLS)
        for i, own in enumerate(names):
            other = names[(i + 1) % 3]
            with self.subTest(in_year_stage=own, off_year_stage=other):
                df = frame(record(2021, **{own: ("2021-04-04", 2), other: ("2019-04-04", 7)}))
                cells, _ = cells_of(df)
                self.assertEqual({r.stage: (r.in_year, r.count) for r in cells.itertuples()},
                                 {own: (True, 2), other: (False, 7)})


class InterpretationTests(unittest.TestCase):
    def test_t2_5_an_entry_matches_exactly_one_cell_and_is_applied(self):
        """T2-5 (fixture): the San Fernando entry (2819-03-01) leaves the cell as entered, attributes it to
        2019, and in a 2019 filing the cell is in-year; the application is one `record_flagged` change."""
        entry = entry_for("san_fernando")
        df = frame(row_of_entry(entry))
        cells, log = cells_of(df, [entry])
        (cell,) = list(cells.itertuples())
        self.assertEqual((cell.date, cell.date_year, cell.filing_year, cell.in_year, cell.in_window),
                         ("2819-03-01", 2019, 2019, True, True))
        (change,) = log
        self.assertEqual((change["action"], change["src"], change["stage"], change["stage_date"]),
                         ("record_flagged", 1, "entitlement", "2819-03-01"))
        self.assertTrue(change["note"].startswith("date_interpreted: 2819-03-01 -> 2019-03-01"))
        self.assertIn(entry["reason"], change["note"])

    def test_t2_5_hughson_interpretation_is_out_of_window_and_the_permit_stays(self):
        """T2-5 (fixture, the part T2 owns): Hughson's interpreted 2017-11-27 entitlement is an out-of-window
        cell that keeps the entered 2027-11-27, and the row's 2021 permit (an off-year cell in the 2022 filing) is
        an in-window cell. The rule 6
        blanking of that cell belongs to T6 (rule table) and is not asserted here."""
        entry = entry_for("hughson")
        row = row_of_entry(entry)
        row.update(BP_ISSUE_DT1="2021-03-03", NO_BUILDING_PERMITS="1")
        cells, _ = cells_of(frame(row), [entry])
        got = {r.stage: (r.date, r.date_year, r.in_year, r.in_window) for r in cells.itertuples()}
        self.assertEqual(got, {"entitlement": ("2027-11-27", 2017, False, False),
                               "permit": ("2021-03-03", 2021, False, True)})

    def test_t2_5_an_entry_matching_no_cell_raises_and_names_the_entry(self):
        """T2-5: an entry that differs from the cell in one identity field, its entered date or its stage matches
        no cell, and the ValueError names that entry as given. Every identity field the matcher compares is
        altered in turn, APN and YEAR among them."""
        entry = entry_for("san_fernando")
        non_identity = {"stage", "date_as_entered", "interpreted_date", "reason", "source"}
        self.assertEqual(set(entry) - non_identity, set(IDENTITY))
        alterations = {c: ("2020" if c == "YEAR" else entry[c] + "X") for c in IDENTITY}
        alterations.update(date_as_entered="2819-03-02", stage="permit")
        for field, value in alterations.items():
            with self.subTest(altered=field):
                altered = dict(entry, **{field: value})
                with self.assertRaises(ValueError) as caught:
                    engine.interpret_dates(frame(row_of_entry(entry)), [altered])
                named = f"{altered['JURIS_NAME']} {altered['YEAR']} {altered['stage']} {altered['date_as_entered']}"
                self.assertIn(named, str(caught.exception))
                self.assertIn("matches no cell", str(caught.exception))

    def test_t2_5_a_year_written_as_a_decimal_matches_the_cell(self):
        """T2-5: the entry's YEAR is compared after YEAR normalisation ("2019.0" is 2019), so an entry written with
        a decimal YEAR matches its one cell and the interpretation is applied."""
        entry = dict(entry_for("san_fernando"), YEAR="2019.0")
        cells, log = cells_of(frame(row_of_entry(entry_for("san_fernando"))), [entry])
        (cell,) = list(cells.itertuples())
        self.assertEqual((cell.date, cell.date_year), ("2819-03-01", 2019))
        self.assertEqual(len(log), 1)

    def test_t2_5_an_entry_matching_two_cells_raises(self):
        entry = entry_for("san_fernando")
        df = frame(row_of_entry(entry), row_of_entry(entry))
        with self.assertRaises(ValueError) as caught:
            engine.interpret_dates(df, [entry])
        self.assertIn("SAN FERNANDO", str(caught.exception))
        self.assertIn("matches 2 cells", str(caught.exception))

    def test_t2_5_the_shipped_entries_all_have_a_stage_the_engine_reads(self):
        self.assertEqual(len(CORRECTIONS), 22)
        self.assertEqual({e["stage"] for e in CORRECTIONS}, set(STAGE_COLS))

    def test_t2_6_no_date_is_rewritten(self):
        """T2-6: a date two years after its filing and one digit from the filing year (2020, 2022) keeps its date, and its
        attributed year is its own year (the superseded one-digit rule would rewrite it); the San Fernando
        output cell equals the input cell and the frame is unchanged."""
        df = frame(record(2020, permit=("2022-05-05", 2)), row_of_entry(entry_for("san_fernando")))
        before = df.copy(deep=True)
        cells, _ = cells_of(df, [entry_for("san_fernando")])
        self.assertEqual({r.src: (r.date, r.date_year) for r in cells.itertuples()},
                         {1: ("2022-05-05", 2022), 2: ("2819-03-01", 2019)})
        self.assertTrue(df.equals(before))
        self.assertEqual(df.loc[1, "ENT_APPROVE_DT1"], "2819-03-01")


class MatchCoverageTests(unittest.TestCase):
    """Revision 28 coverage still missing before T2b (the spaces and decimal-YEAR tests above cover A3 and
    H3): the T2-5 entry match must bind on every identity column (surviving mutants B1, B3-B9 of
    t2/audit/mutate.py). Green on the current code; each subTest kills its mutant."""

    def test_t2_5_every_identity_column_binds_when_matching(self):
        entry = entry_for("san_fernando")
        for column in ("JURIS_NAME", "CNTY_NAME", "YEAR", "APN", "STREET_ADDRESS", "JURS_TRACKING_ID",
                       "PROJECT_NAME", "UNIT_CAT", "TENURE"):
            with self.subTest(column=column):
                altered = dict(entry)
                altered[column] = "2020" if column == "YEAR" else "zzz-alt"
                with self.assertRaises(ValueError) as caught:
                    engine.interpret_dates(frame(row_of_entry(entry)), [altered])
                self.assertIn("matches no cell", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
