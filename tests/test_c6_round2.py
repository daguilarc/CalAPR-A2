"""C6 round 2 (openspec rows C6-1 reworded, C6-6..C6-10, address conventions 13-15, identity items 2 and 5).

Each test names the settlement it pins; the cases are the shapes of the C6 re-run report
(`archive/evidence-2026-11-29/t10r/c6_rerun_report.md`).
"""
import json
import tempfile
import unittest
from pathlib import Path
from runpy import run_path

import pandas as pd

_here = Path(__file__).parent
_row = run_path(str(_here / "test_row_level.py"))
_cell = run_path(str(_here / "test_cell_level.py"))
_gran = run_path(str(_here / "test_granularity.py"))
engine, identity = _row["engine"], _row["identity"]
record, stage_case, resolve, changes = (_row[n] for n in ("record", "stage_case", "resolve", "changes"))
cell_row, cell_resolve = _cell["cell_row"], _cell["resolve"]
filing_row, gran_resolve = _gran["filing_row"], _gran["resolve"]


class PermitWordTests(unittest.TestCase):
    """Identity item 2: letters-only words are dropped anywhere in the token, not only as a prefix."""

    def equal(self, a, b):
        return identity.permit_relation(identity.permit_key(a), identity.permit_key(b))

    def test_letters_only_words_anywhere_are_dropped(self):
        for a, b in (("BLDG-R-2023-01688 ADU", "BLDG-R-2023-01688"),
                     ("1041 Hacienda Dr", "1041 Hacienda"),
                     ("D-22-011, B23-0122 (Detached ADU)", "D-22-011, B23-0122"),
                     ("22-011 ADU", "22-011")):
            with self.subTest(a=a, b=b):
                self.assertEqual(self.equal(a, b), "equal")

    def test_controls(self):
        self.assertEqual(self.equal("B-24-22 ADU", "B-24-23"), "differs")
        self.assertEqual(self.equal("BP49946-18rev", "49946-18rev"), "equal")  # glued letters stay as before
        self.assertEqual(identity.permit_key("ADU ONLY"), ())
        self.assertEqual(identity.permit_key("Bldg 4"), ())


class CopyMissingTokenTests(unittest.TestCase):
    """C6-1 (reworded): the differing column may hold a missing token (`N/A`), not only blank."""

    def test_missing_tokens_make_a_copy(self):
        intact = {**record("12 MAIN ST", permit="X-100", apn="53820510002"), "NOTES": "n", "PROJECT_NAME": "P",
                  "PRIOR_APN": "022-342-25"}
        for column, token in (("APN", "N/A"), ("NOTES", "N/A"), ("PRIOR_APN", "none"), ("PROJECT_NAME", "NULL"),
                              ("JURS_TRACKING_ID", "N/A")):
            with self.subTest(column=column, token=token):
                result, _ = resolve([intact, {**intact, column: token}])
                dropped = changes(result, "row_deduplicated")
                self.assertEqual({s: d.related_src for s, d in dropped.items()}, {2: 1})
                typo, = result.copy_typos
                self.assertEqual((typo.field, typo.value_as_entered), (column, token))

    def test_identifier_columns_with_no_digit_or_placeholder_are_missing_other_columns_are_not(self):
        intact = {**record("12 MAIN ST", permit="X-100", apn="53820510002"), "NOTES": "n"}
        for column, value in (("APN", "Pending"), ("JURS_TRACKING_ID", "SFR")):
            with self.subTest(column=column):
                result, _ = resolve([intact, {**intact, column: value}])
                self.assertEqual(set(changes(result, "row_deduplicated")), {2})
        for column, value in (("NOTES", "Duplex"), ("TENURE", "Renter")):
            with self.subTest(column=column):  # a value is not missing because it has no digit
                result, _ = resolve([intact, {**intact, column: value}])
                self.assertEqual(changes(result, "row_deduplicated"), {})


class ProjectRowTests(unittest.TestCase):
    def test_c6_6_a_project_row_and_a_count_one_row_relate_only_through_r7(self):
        """Dixon 1535 Stonecrop Lane (src 817901) against the 180-unit project row (src 83601)."""
        unit = cell_row(2021, "2020-01-14", count="1", address="1535 STONECROP LN")
        unit["JURS_TRACKING_ID"] = "2021-0029"
        project = cell_row(2022, "2022-01-12", count="180", address="")
        project["JURS_TRACKING_ID"] = "PA 21-29"
        for rows in ([unit, project], [project, unit]):
            _, actions = cell_resolve(rows)
            src = rows.index(unit) + 1
            self.assertEqual((actions[src, "entitlement"].action, actions[src, "entitlement"].rule),
                             ("relocate", "only_record"))

    def test_c6_6_controls_two_count_one_rows_and_two_project_rows_still_relate(self):
        owner = cell_row(2022, "2022-01-12", count="1")
        copy = cell_row(2021, "2022-01-12", count="1")
        _, actions = cell_resolve([copy, owner])
        self.assertEqual(actions[1, "entitlement"].rule, "owned_elsewhere")
        owner, copy = ({**r, "NO_ENTITLEMENTS": "5"} for r in (owner, copy))
        _, actions = cell_resolve([copy, owner])
        self.assertEqual(actions[1, "entitlement"].rule, "owned_elsewhere")


class ProjectNameTests(unittest.TestCase):
    def test_c6_7_missing_project_name_never_links_in_r7(self):
        for name in ("N/A", "n/a", "NA", "None", "NULL", ""):
            with self.subTest(name=name):
                project = filing_row(2022, 100, quantity=10, project=name)
                unit = filing_row(2021, 2, project=name)
                self.assertFalse(gran_resolve([project, unit])[3].groups)
        project = filing_row(2022, 100, quantity=10, project="Oak Commons")  # control: a real name links
        unit = filing_row(2021, 2, project="OAK COMMONS")
        self.assertTrue(gran_resolve([project, unit])[3].groups)

    def test_c6_8_project_name_permit_ids_enter_the_project_number_census(self):
        def rec(address, name):
            return {**record(address), "PROJECT_NAME": name, "JURS_TRACKING_ID": ""}
        frame = [rec("1 A ST", "PRJ2020-000294"), rec("2 B ST", "PRJ2020-000294")]
        keys = identity.permit_key("PRJ2020-000294")
        self.assertIn(keys[0], identity.build_context(frame).projects_of(frame[0]))
        control = [rec("1 A ST", "PRJ2020-000294"), rec("1 A ST", "PRJ2020-000294")]
        self.assertFalse(identity.build_context(control).project_numbers)
        free_text = [rec("1 A ST", "Oak Commons 2"), rec("2 B ST", "Oak Commons 2")]
        self.assertFalse(identity.build_context(free_text).project_numbers)


class UnlabeledDateMergeTests(unittest.TestCase):
    def test_c6_9_d1t_does_not_merge_unlabeled_rows(self):
        """Curtis Ln UNIT 2: no permit, no house number, dates one character apart."""
        first = {**record("CURTIS LN, UNIT 2"), "BP_ISSUE_DT1": "2021-11-12", "YEAR": "2021"}
        second = {**first, "BP_ISSUE_DT1": "2021-11-17"}
        result, cells = resolve([first, second])
        self.assertEqual(changes(result, "row_deduplicated"), {})
        # control: a house number or a permit makes the same pair one unit
        for label in ({"STREET_ADDRESS": "12 CURTIS LN, UNIT 2"}, {"JURS_TRACKING_ID": "B21-100"}):
            result, _ = resolve([{**first, **label}, {**second, **label}])
            self.assertEqual(set(changes(result, "row_deduplicated")), {2}, label)

    def test_item_7_a_one_unit_entry_forces_one_unit_for_unlabeled_rows(self):
        """The `n/a` Riverside pair (`one_unit`, completion 2022-05-09 / 2022-12-15)."""
        base = {**record("n/a", county="Riverside", apn="654190022"), "YEAR": "2022", "BP_ISSUE_DT1": "",
                "NO_BUILDING_PERMITS": "", "ENT_APPROVE_DT1": "", "NO_ENTITLEMENTS": "",
                "UNIT_CAT": "MH", "TENURE": "Renter"}
        first = {**base, "CO_ISSUE_DT1": "2022-05-09", "NO_OTHER_FORMS_OF_READINESS": "1"}
        second = {**base, "CO_ISSUE_DT1": "2022-12-15", "NO_OTHER_FORMS_OF_READINESS": "1"}
        case = stage_case(first, second, "completion", "one_unit")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            path.write_text(json.dumps([case]), encoding="utf-8")
            result, cells = resolve([first, second], case_path=path)
            self.assertEqual({s: d.related_src for s, d in changes(result, "row_deduplicated").items()}, {2: 1})
        result, _ = resolve([first, second])  # no entry: nothing says they are one unit
        self.assertEqual(changes(result, "row_deduplicated"), {})


class R7DirectionalTests(unittest.TestCase):
    """Convention 13 in R7: `pre` (a directional on one side only) is the same street."""

    def linked(self, project_address, unit_address, **kw):
        project = filing_row(2022, 100, quantity=10, apn="514009", address=project_address)
        unit = filing_row(2021, 2, apn="514009000", address=unit_address)
        return bool(gran_resolve([project, unit])[3].groups)

    def test_parcel_and_street_name_link_across_a_one_sided_directional(self):
        self.assertTrue(self.linked("100 N OAK AVE", "2 OAK AVE"))
        self.assertTrue(self.linked("100 OAK AVE", "2 N OAK AVE"))
        self.assertTrue(self.linked("100 N OAK AVE", "2 OAK AVE N"))  # position does not matter
        self.assertFalse(self.linked("100 N OAK AVE", "2 S OAK AVE"))  # different directionals: different streets
        self.assertFalse(self.linked("100 N OAK AVE", "2 ELM AVE"))

    def test_range_membership_across_a_one_sided_directional(self):
        project = filing_row(2022, 700, quantity=10, address="131-133 1/2 S NORMANDIE AVE")
        unit = filing_row(2021, 131, address="131 NORMANDIE AVE")
        self.assertTrue(gran_resolve([project, unit])[3].groups)
        other = filing_row(2021, 131, address="131 N NORMANDIE AVE")
        self.assertFalse(gran_resolve([project, other])[3].groups)


class ParcelValueTests(unittest.TestCase):
    def test_c6_10_prior_apn_is_a_parcel_value(self):
        """Hacienda Heights 887174 / 510427: disjoint APN lists, equal PRIOR_APN."""
        relation = identity.parcel_relation
        self.assertEqual(relation("111111111", "8217032017", "222222222", "8217032017"), "equal")
        self.assertEqual(relation("111111111", "", "222222222", "8217032017"), "differs")
        self.assertEqual(relation("111111111", "8217032017", "8217032017", ""), "equal")


class DirectionalTests(unittest.TestCase):
    rel = staticmethod(identity.address_relation)

    def test_convention_13(self):
        self.assertEqual(self.rel("3624 N GRIFFIN AVE", "3624 GRIFFIN AVE N"), "eq")
        self.assertEqual(self.rel("126 E GRAND VIEW", "126 W GRAND VIEW"), "ne")
        self.assertEqual(self.rel("126 E GRAND VIEW", "126 W GRAND VIEW AVE"), "ne")
        self.assertEqual(self.rel("617 W LA VERNE ST", "617 S LA VERNE ST"), "ne")
        self.assertEqual(self.rel("1238 37TH PL W", "1238 W 37TH PL"), "eq")
        self.assertEqual(self.rel("131 S NORMANDIE AVE", "131 NORMANDIE AVE"), "pre")
        self.assertEqual(self.rel("131 NORMANDIE AVE", "131 NORTH NORMANDIE AVENUE"), "pre")
        self.assertEqual(self.rel("131 N NORMANDIE AVE", "131 NORTH NORMANDIE AVENUE"), "eq")

    def test_convention_14(self):
        self.assertEqual(self.rel("624 O'Melveny Avenue", "624 OMELVENY AVE"), "eq")
        self.assertEqual(self.rel("10221 Hunter's Hill", "10221 Hunters Hill"), "eq")
        self.assertEqual(self.rel("520 FLORENCE AVE A & B", "520 FLORENCE AVE A&B"), "eq")
        self.assertEqual(self.rel("520 FLORENCE AVE A & B", "520 FLORENCE AVE A & C"), "unit_ne")
        self.assertEqual(self.rel("12 & 14 MAIN ST", "12&14 MAIN ST"), "eq")  # still holds
        self.assertEqual(self.rel("2 ST. JOHN'S RD", "2 ST JOHNS RD"), "eq")

    def test_convention_15(self):
        self.assertEqual(self.rel("123 MAIN ST (LOT 11)", "123 MAIN ST LOT 11"), "eq")
        self.assertEqual(self.rel("123 MAIN ST (LOT 11)", "123 MAIN ST (LOT 12)"), "unit_ne")
        self.assertEqual(self.rel("123 MAIN ST (lot #4)", "123 MAIN ST #4"), "eq")
        self.assertEqual(self.rel("123 MAIN ST (LOT 11)", "123 MAIN ST"), "umiss")
        self.assertEqual(self.rel("123 MAIN ST (REAR)", "123 MAIN ST"), "eq")  # other parentheses stay dropped
        self.assertEqual(identity.address_missing("(LOT 11)"), True)


if __name__ == "__main__":
    unittest.main()
