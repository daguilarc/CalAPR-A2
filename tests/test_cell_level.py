"""Diego's T4 checks exercise production cell verdicts before T6 writes CSVs."""
from collections import Counter
import json
from pathlib import Path
from runpy import run_path
import unittest

import pandas as pd


row_tests = run_path(str(Path(__file__).with_name("test_row_level.py")))
ROOT, engine, record = (row_tests[name] for name in ("ROOT", "engine", "record"))


def cell_row(filing, date, *, count="1", address="12 MAIN ST", notes=""):
    row = record(address, permit="B21-123", notes=notes)
    row.update(YEAR=str(filing), ENT_APPROVE_DT1=date, NO_ENTITLEMENTS=count,
               BP_ISSUE_DT1="", NO_BUILDING_PERMITS="")
    return row


def resolve(rows):
    frame = pd.DataFrame(rows)
    cells = engine.build_cells(frame)
    identity = engine.build_row_identity(frame)
    result = engine.resolve_rows(frame, cells, identity)
    return cells, engine.resolve_cells(cells, identity, result)


def projected(cells, dispositions):
    counts = Counter()
    for cell in cells.itertuples(index=False):
        outcome = dispositions.get((cell.src, cell.stage))
        if outcome and outcome.destination_year is not None:
            counts[outcome.destination_year, cell.stage] += cell.count
    return counts


class CellLevelTests(unittest.TestCase):
    def test_j1_earliest_latest_and_neither_in_window(self):
        """T4-1–3: J1 owns conflicting off-year counts at the chosen attributed year."""
        cases = [
            ((2020, "2019-05-01"), (2021, "2019-06-01"), 1),
            ((2018, "2016-01-01"), (2020, "2019-02-01"), 2),
            ((2018, "2016-01-01"), (2020, "2017-02-01"), None),
        ]
        for left, right, survivor in cases:
            with self.subTest(left=left, right=right):
                rows = [cell_row(*left), cell_row(*right)]
                rows[0].update(BP_ISSUE_DT1=f"{left[0]}-03-01", NO_BUILDING_PERMITS="1")
                cells, actions = resolve(rows)
                dispositions = [actions[n, "entitlement"] for n in (1, 2)]
                self.assertEqual([d.rule for d in dispositions], ["conflict_all_off_year"] * 2)
                self.assertEqual([d.action for d in dispositions],
                                 ["relocate" if n == survivor else "blank" for n in (1, 2)])
                self.assertEqual(projected(cells, actions)[2019, "entitlement"], int(survivor is not None))
                self.assertEqual(actions[1, "permit"].action, "keep")

    def test_j1_same_filing_agreement_and_file_order(self):
        """T4-4: other filings decide the value before source order can break a tie."""
        rows = [cell_row(2020, "2019-05-01"), cell_row(2020, "2019-06-01", notes="Updated date"),
                cell_row(2021, "2019-06-01")]
        for length, winner in ((3, 2), (2, 1)):
            cells, actions = resolve(rows[:length])
            self.assertEqual(projected(cells, actions)[2019, "entitlement"], 1)
            self.assertEqual(actions[winner, "entitlement"].action, "relocate")
            if length == 2:
                self.assertEqual(actions[1, "entitlement"].note, engine._DATE_FALLBACK_NOTE)

    def test_owner_and_off_year_permit_attribution(self):
        """T4-5–8/10: owner choice and stale carriers leave unrelated stages intact."""
        rows = [cell_row(2019, "2019-01-01"), cell_row(2020, "2019-01-01"),
                cell_row(2021, "2018-01-01"), cell_row(2022, "2022-01-01")]
        rows[2].update(BP_ISSUE_DT1="2021-03-01", NO_BUILDING_PERMITS="1")
        _, actions = resolve(rows)
        self.assertEqual(actions[2, "entitlement"].rule, "owned_elsewhere")
        self.assertEqual(actions[3, "entitlement"].rule, "conflict_with_in_year_owner")
        self.assertEqual(actions[3, "permit"].action, "keep")
        # S2-1 (S4 task 2): one home, in-year 2019 and 2022 with the same count, counts once at the earlier date
        self.assertIn("s2_1_high_likelihood", actions[1, "entitlement"].flags)
        self.assertEqual((actions[4, "entitlement"].action, actions[4, "entitlement"].rule), ("blank", "s2_1_once"))
        cells, actions = resolve([cell_row(year, "2019-01-01") for year in (2020, 2021, 2022)])
        self.assertEqual(projected(cells, actions)[2019, "entitlement"], 1)
        self.assertEqual(actions[1, "entitlement"].rule, "stale_carrier")
        cells, actions = resolve([cell_row(2018, "2017-01-01")])
        self.assertEqual(actions[1, "entitlement"].rule, "out_of_window")
        self.assertEqual(projected(cells, actions), {})

    def test_chino_two_addresses_share_permit_but_keep_two_units(self):
        """T4-9: the original I20 pair contributes both 2023 permits."""
        case = next(c for c in json.loads((ROOT / "tests/fixtures/identity_cases.json").read_text())["cases"]
                    if c["id"] == "I20")
        rows = [dict(case[f"record_{side}"]) for side in ("a", "b")]
        for row in rows:
            row.pop("src_row")
        cells, actions = resolve(rows)
        self.assertEqual(projected(cells, actions), {(2023, "permit"): 2, (2023, "entitlement"): 1,
                                                     (2025, "completion"): 1})
        self.assertEqual(actions[2, "permit"].action, "relocate")

    def test_undated_copy_and_filing_year_fallback(self):
        """T4-11: a dated twin replaces a copy while an isolated count stays."""
        rows = [cell_row(2024, "2024-11-06", count="2"), cell_row(2025, "", count="2"),
                cell_row(2025, "", address="13 MAIN ST")]
        cells, actions = resolve(rows)
        self.assertEqual(projected(cells, actions), {(2024, "entitlement"): 2, (2025, "entitlement"): 1})
        self.assertEqual(actions[2, "entitlement"].action, "dedup")
        self.assertEqual(actions[2, "entitlement"].related_src, 1)
        self.assertIn("undated_counted_in_filing_year", actions[3, "entitlement"].flags)

    def test_direct_same_and_near_copy_paths(self):
        """T4-13: ordinary NEAR carriers and single off-year cells remain reachable."""
        rows = [cell_row(2020, "2019-01-01"), cell_row(2021, "2019-01-01")]
        rows[1]["APN"] = "123"
        rows[0]["APN"] = "456"
        cells, actions = resolve(rows)
        self.assertEqual(actions[1, "entitlement"].rule, "near_unit_copy")
        self.assertEqual(projected(cells, actions)[2019, "entitlement"], 1)
        cells, actions = resolve(rows[:1])
        self.assertEqual(actions[1, "entitlement"].rule, "only_record")
        self.assertEqual(projected(cells, actions)[2019, "entitlement"], 1)

    def test_real_notes_decisions_change_only_the_reviewed_stage(self):
        """T4-15: wording changes merge only by the filed directive and distinct units stay."""
        places = ("1095 ROLLINS", "2775 SHINN", "11028 S BURIN", "16218 S CARESS",
                  "619 IMPERIAL", "1471 W 153RD", "16111 FAIRGROVE")
        entries = json.loads((ROOT / "data-cleanup/reference/disambiguation_cases.json").read_text())
        checked = set()
        for entry in entries:
            if "case" not in entry:  # a `count_from` entry holds `counted` and `copies`, not a pair
                continue
            address = entry["case"]["street_address"].upper()
            for place in places:
                if address.startswith(place):
                    break
            else:
                continue
            with self.subTest(place=place, stage=entry["stage"]):
                checked.add(place)
                stage = entry["stage"]
                _, date, count = engine.STAGES[stage]
                records = []
                for side in (entry["case"], entry["partner"]):
                    row = record(side["street_address"], permit=side["jurs_tracking_id"],
                                 notes=side["notes"], apn=side["apn"])
                    for _, date_col, count_col in engine.STAGES.values():
                        row[date_col], row[count_col] = "", ""
                    row.update(JURIS_NAME=entry["juris"], YEAR=side["filing_year"],
                               PROJECT_NAME=side["project_name"], UNIT_CAT=side["unit_cat"],
                               TENURE=side["tenure"])
                    row[date], row[count] = side["stage_date"], side["stage_count"]
                    records.append(row)
                cells, actions = resolve(records)
                chosen = [action for action in actions.values() if action.destination_year is not None]
                merge = place == "1095 ROLLINS"
                self.assertEqual(len(chosen), 1 if merge else 2)
                self.assertEqual(sum(projected(cells, actions).values()),
                                 int(records[0][count]) * (1 if merge else 2))
                notes = [action.note for action in actions.values() if action.note]
                self.assertEqual(notes, ["one_unit_concat_notes"] if merge else [])
        self.assertEqual(checked, set(places))

        cells, actions = resolve([cell_row(2020, "2020-01-01", notes="Recorded note"),
                                  cell_row(2021, "2020-01-01")])
        self.assertEqual(projected(cells, actions)[2020, "entitlement"], 1)
        self.assertEqual(actions[2, "entitlement"].note, "")

    def test_conservation_reader_catches_a_missing_discard(self):
        """T4-12: missing discarded cells would overstate the year/stage totals."""
        cells, actions = resolve([cell_row(2019, "2019-01-01"), cell_row(2020, "2019-01-01")])
        before = Counter()
        discarded = []
        expected = projected(cells, actions)
        for row in cells.to_dict("records"):
            key = row["date_year"], row["stage"]
            before[key] += row["count"]
            if actions[row["src"], row["stage"]].action == "blank":
                discarded.append((key, row["count"]))
        self.assertEqual(len(discarded), 1)
        after = before.copy()
        for key, count in discarded:
            after[key] -= count
        self.assertEqual(after, expected)
        self.assertNotEqual(before, expected)


if __name__ == "__main__":
    unittest.main()
