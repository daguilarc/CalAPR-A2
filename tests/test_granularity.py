"""R7 project and unit totals over P6's actual cell decisions."""

import json
from pathlib import Path
from runpy import run_path
import unittest

import pandas as pd


cell_tests = run_path(str(Path(__file__).with_name("test_cell_level.py")))
ROOT, engine, record, cell_row, projected = (
    cell_tests[name] for name in ("ROOT", "engine", "record", "cell_row", "projected")
)
EVENT = "2022-06-01"


def filing_row(year, number, *, quantity=1, project="", date=EVENT, address=None, permit=None, apn=""):
    row = cell_row(year, date, count=str(quantity), address=address or f"{number} OAK AVE")
    row.update(PROJECT_NAME=project, JURS_TRACKING_ID=permit or f"X-23-{number}", APN=apn,
               VLOW_INCOME_DR=str(quantity))
    return row


def resolve(rows):
    frame = pd.DataFrame(rows)
    cells = engine.build_cells(frame)
    identity = engine.build_row_identity(frame)
    row_actions = engine.resolve_rows(frame, cells, identity)
    p6 = engine.resolve_cells(cells, identity, row_actions)
    return cells, identity, p6, engine.resolve_granularity(frame, cells, identity, p6)


class GranularityTests(unittest.TestCase):
    def test_larger_filing_total_and_disabled_linker(self):
        for unit_count, winner, class_name in ((6, 2022, "below"), (10, 2022, "equal"), (12, 2021, "below")):
            with self.subTest(unit_count=unit_count):
                project = filing_row(2022, 100, quantity=10, project="Oak Commons")
                units = [filing_row(2021, n + 1, project="OAK COMMONS") for n in range(unit_count)]
                cells, _, p6, p7 = resolve([project, *units])
                final = p7.cell_dispositions
                self.assertEqual([g.classification for g in p7.groups], [class_name])
                self.assertEqual(projected(cells, final)[2022, "entitlement"], max(unit_count, 10))
                self.assertEqual(projected(cells, p6)[2022, "entitlement"], unit_count + 10)
                losers = range(2, unit_count + 2) if winner == 2022 else (1,)
                self.assertEqual({src for (src, _), a in final.items() if a.rule == "granularity_subset"},
                                 set(losers))
                flags = [a for a in final.values() if "granularity_unit_sum_exceeds_project" in a.flags]
                self.assertEqual(len(flags), unit_count if unit_count > 10 else 0)
                for a in flags:
                    prefix, distribution = a.note.split(" ", 1)
                    self.assertEqual(prefix, "granularity_unit_sum_exceeds_project")
                    self.assertEqual(json.loads(distribution), {
                        "project_tiers": {"2022": {"VLOW_INCOME_DR": 10}},
                        "unit_tiers": {"2021": {"VLOW_INCOME_DR": 12}},
                    })

    def test_same_filing_stage_and_date_and_count_one_controls(self):
        project = filing_row(2022, 100, quantity=10, project="Oak Camps")
        # Named completion pair from before_code_audit/attack/a3_granularity_linker.out.
        santa_clara = []
        for address, permit, count in (("2910 Sanor Pl #107", "BLD201745511", "6"),
                                       ("3482 TOOMEY PL", "BLD201745489", "1")):
            row = cell_row(2020, "", address=address)
            row.update(JURIS_NAME="SANTA CLARA", CNTY_NAME="Santa Clara", PROJECT_NAME="LSAP SH 996 units",
                       JURS_TRACKING_ID=permit, NO_ENTITLEMENTS="", CO_ISSUE_DT1="2020-03-18",
                       NO_OTHER_FORMS_OF_READINESS=count)
            santa_clara.append(row)
        cases = [
            santa_clara,
            [project, filing_row(2021, 2, project="Oak Camps", date="2022-06-02")],
            [project, {**filing_row(2021, 2, project="Oak Camps"),
                       "NO_ENTITLEMENTS": "", "BP_ISSUE_DT1": EVENT, "NO_BUILDING_PERMITS": "1"}],
            [{**project, "NO_ENTITLEMENTS": "1"}, filing_row(2021, 2, project="Oak Camps")],
        ]
        for rows in cases:
            with self.subTest(rows=rows):
                _, _, p6, p7 = resolve(rows)
                self.assertEqual(p7.groups, ())
                self.assertEqual(p7.cell_dispositions, p6)
        cells, _, _, p7 = resolve(santa_clara)
        self.assertEqual(projected(cells, p7.cell_dispositions)[2020, "completion"], 7)

    def test_ranges_and_two_number_lists(self):
        for series, inside, outside in (("661-685", (663,), (687,)),
                                        ("12&14", (12, 14), (13,)),
                                        ("12/14", (12, 14), (13,))):
            for number, expected in [(n, True) for n in inside] + [(n, False) for n in outside]:
                with self.subTest(series=series, number=number):
                    rows = [filing_row(2022, 700, quantity=10, address=f"{series} S KINNEY WAY"),
                            filing_row(2021, number, address=f"{number} SOUTH KINNEY WAY")]
                    _, _, p6, p7 = resolve(rows)
                    self.assertEqual(p7.cell_dispositions[2, "entitlement"].rule == "granularity_subset",
                                     expected)
                    self.assertIn(p6[2, "entitlement"].action, ("keep", "relocate"))

    def test_parcel_corrob_and_project_number(self):
        project = filing_row(2022, 100, quantity=10, apn="514009")
        unit = filing_row(2021, 2, apn="514009000", address="2 ELM AVE")
        self.assertFalse(resolve([project, unit])[3].groups)
        self.assertTrue(resolve([project, {**unit, "STREET_ADDRESS": "2 OAK AVE"}])[3].groups)
        self.assertTrue(resolve([{**project, "PROJECT_NAME": "Park"}, {**unit, "PROJECT_NAME": "Park"}])[3].groups)
        shared = "DEV2016-00138"
        rows = [
            {**project, "JURS_TRACKING_ID": shared},
            {**unit, "JURS_TRACKING_ID": f"{shared} / BL-121-2"},
            filing_row(2021, 4, address="4 ELM AVE", permit=f"{shared} / BL-121-4"),
        ]
        self.assertEqual(resolve(rows)[3].groups[0].sources, (1, 2, 3))

    def test_anaheim_filed_counts_and_exact_routing(self):
        entries = json.loads((ROOT / "data-cleanup/reference/disambiguation_cases.json").read_text())
        sides = [e[side] for e in entries if e["verdict"] == "project_unit_reconcile" for side in ("case", "partner")]
        rows = []
        for item in sides:
            row = record(item["street_address"], county="Orange", permit=item["jurs_tracking_id"],
                         apn=item["apn"], notes=item["notes"])
            row.update(JURIS_NAME="ANAHEIM", YEAR=item["filing_year"], PROJECT_NAME=item["project_name"],
                       UNIT_CAT=item["unit_cat"], TENURE=item["tenure"], BP_ISSUE_DT1=item["stage_date"],
                       NO_BUILDING_PERMITS=item["stage_count"], ENT_APPROVE_DT1="", NO_ENTITLEMENTS="")
            rows.append(row)
        cells, identity, p6, p7 = resolve(rows)
        self.assertEqual(identity.case_verdicts, {(1, 2, "permit"): "project_unit_reconcile",
                                                  (3, 4, "permit"): "project_unit_reconcile"})
        self.assertEqual(projected(cells, p6)[2019, "permit"], 24)
        self.assertEqual(projected(cells, p7.cell_dispositions)[2019, "permit"], 12)
        self.assertEqual([(g.stage, g.date, g.sources, g.classification) for g in p7.groups],
                         [("permit", "2019-11-08", (1, 2, 3, 4), "equal")])
        self.assertEqual([p7.cell_dispositions[src, "permit"].action for src in (1, 2, 3, 4)],
                         ["blank", "keep", "blank", "keep"])


if __name__ == "__main__":
    unittest.main()
