"""C6 round 3 (openspec rule 3..rule 9, address conventions 16-19, identity items 2 and 3).

Shapes come from `archive/evidence-2026-11-29/{c6_11_12/v2,undecided,t10r2}/`.
"""
import json
import tempfile
import unittest
from unittest import mock
from dataclasses import replace
from pathlib import Path
from runpy import run_path

import pandas as pd

_here = Path(__file__).parent
_mat = run_path(str(_here / "test_materialize.py"))
_row = run_path(str(_here / "test_row_level.py"))
engine, identity = _row["engine"], _row["identity"]
record, resolve, changes = _row["record"], _row["resolve"], _row["changes"]
SOURCE_COLUMNS, source = _mat["SOURCE_COLUMNS"], _mat["source"]


def run(rows, *, mutate=None):
    """The pipeline up to `materialize` on prefilter-shaped rows; `mutate(row_rules, p7)` edits decisions."""
    prefilter = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
    accepted = list(range(1, len(prefilter) + 1))
    cells = engine.build_cells(prefilter)
    evidence = engine.build_row_identity(prefilter, source_positions=accepted)
    row_rules = engine.resolve_rows(prefilter, cells, evidence, source_positions=accepted)
    p6 = engine.resolve_cells(cells, evidence, row_rules)
    p7 = engine.resolve_granularity(prefilter, cells, evidence, p6, source_positions=accepted)
    dispositions = dict(p7.cell_dispositions)
    if mutate:
        mutate(row_rules, dispositions)
    return engine.materialize(prefilter.copy(), cells, row_rules, dispositions)


def with_count(row, stage_count, tier="VLOW_INCOME_DR", count_col="NO_ENTITLEMENTS"):
    return {**row, count_col: str(stage_count), tier: str(stage_count)}


class FlagAndCountLogTests(unittest.TestCase):
    def test_c6_17_a_cell_keeps_every_flag(self):
        rows = [source(2025, "10 Pine St", ent="2025-04-06")]

        def mutate(row_rules, dispositions):
            dispositions[1, "entitlement"] = replace(dispositions[1, "entitlement"], flags=("flag_a", "flag_b"))
            row_rules.row_dispositions[1] = (engine.RowDisposition("record_flagged", "row_a"),
                                             engine.RowDisposition("record_flagged", "row_b"))

        log = run(rows, mutate=mutate).verification
        flagged = [(r["stage"], r["rule"]) for r in log if r["action"] == "record_flagged"]
        self.assertEqual(sorted(flagged), [("", "row_a"), ("", "row_b"), ("entitlement", "flag_a"),
                                           ("entitlement", "flag_b")])

    def test_c6_18_the_conflicting_count_is_logged_as_entered(self):
        """Los Gatos 258 Union Ave: 3 entitled residences in 2019, 4 in 2022; the 4 is logged."""
        kept = with_count(source(2019, "258 UNION AVE", ent="2019-05-07"), 3)
        other = with_count(source(2022, "258 UNION AVE", ent="2019-05-07"), 4)
        typos = [r for r in run([kept, other]).typos if r["kind"] == "conflicting_count"]
        self.assertEqual([(r["source"], r["stage"], r["value_as_entered"], r["interpreted_value"]) for r in typos],
                         [(2, "entitlement", "4", "3")])
        self.assertIn("source 1", typos[0]["reason"])
        # control: a different date with the same count is not a count conflict
        same_count = with_count(source(2022, "258 UNION AVE", ent="2019-06-07"), 3)
        self.assertEqual([r for r in run([kept, same_count]).typos if r["kind"] == "conflicting_count"], [])


class AddressConventionTests(unittest.TestCase):
    rel = staticmethod(identity.address_relation)

    def test_convention_16_suffix_words(self):
        self.assertEqual(self.rel("1038 Regal Canyon Drive", "1038 Regal Canyon Road"), "ne")
        self.assertEqual(self.rel("1038 Regal Canyon Dr", "1038 Regal Canyon Drive"), "eq")
        self.assertEqual(self.rel("729 HERSHEY AVE AVE A", "729 HERSHEY AVE A"), "eq")  # a doubled suffix reads once
        self.assertEqual(self.rel("729 HERSHEY AVE AVE", "729 HERSHEY AVE"), "eq")
        # convention 16 (2026-11-30): no fuzzy matching, except the one explicit misspelling `CICLE` = `CIRCLE`
        self.assertEqual(self.rel("1348 RIVER RUN CICLE", "1348 RIVER RUN CIRCLE"), "eq")
        parsed = identity._parse_address("12 OAK COURT AVE")  # the last suffix word is the suffix
        self.assertEqual((parsed.name, parsed.suffix), (("OAK", "COURT"), "AVE"))

    def test_convention_16_equal_parcel_and_permit_make_a_suffix_difference_pre(self):
        def rec(address, **kw):
            return {"JURIS_NAME": "X", "CNTY_NAME": "Y", "YEAR": "2024", "STREET_ADDRESS": address,
                    "JURS_TRACKING_ID": "B24-100", "APN": "123456789", "PRIOR_APN": "", "PROJECT_NAME": "",
                    "UNIT_CAT": "SFD", "TENURE": "Owner", **kw}
        a, b = rec("1038 Regal Canyon Drive"), rec("1038 Regal Canyon Road")
        relation = identity.relate(a, b, identity.Context())
        self.assertEqual((relation.components["address"], relation.verdict), ("pre", "SAME"))
        self.assertTrue(relation.suffix_entry)
        for override in ({"APN": "987654321"}, {"JURS_TRACKING_ID": "B24-101"}):
            relation = identity.relate(a, {**b, **override}, identity.Context())
            self.assertEqual(relation.components["address"], "ne")
            self.assertFalse(relation.suffix_entry)

    def test_convention_16_the_suffix_difference_is_logged(self):
        def row(year, address):
            return source(year, address, permit="2024-05-01", APN="123456789", JURS_TRACKING_ID="B24-100")
        rows = [row(2024, "1038 Regal Canyon Drive"), row(2024, "1038 Regal Canyon Road")]
        typos = [r for r in run(rows).typos if r["kind"] == "address_suffix_entry"]
        self.assertEqual([(r["source"], r["value_as_entered"]) for r in typos], [(2, "1038 Regal Canyon Road")])

    def test_convention_17_all_zero_house_number_is_missing(self):
        for text in ("0 - Vacant E Avenue S, Littlerock CA", "0 MAIN ST", "00 MAIN ST"):
            self.assertIsNone(identity._parse_address(text), text)
        self.assertIsNotNone(identity._parse_address("10 MAIN ST"))
        self.assertEqual(self.rel("0 MAIN ST", "0 MAIN ST"), "m")

    def test_convention_18_trailing_number_before_a_locality_tail_and_comma_segments(self):
        self.assertEqual(self.rel("185 Saxony Rd 600 Encinitas CA", "185 Saxony Rd 700 Encinitas CA"), "unit_ne")
        self.assertEqual(self.rel("185 Saxony Rd 600 Encinitas CA 92024", "185 Saxony Rd 600, Encinitas, CA"), "eq")
        self.assertEqual(self.rel("185 Saxony Rd 600 Encinitas CA", "185 Saxony Rd Encinitas CA"), "umiss")
        self.assertEqual(self.rel("185 Saxony Rd, 91, Encinitas", "185 Saxony Rd, 92, Encinitas"), "unit_ne")
        self.assertEqual(self.rel("185 Saxony Rd, 91, Encinitas", "185 Saxony Rd #91"), "eq")
        self.assertEqual(self.rel("185 Saxony Rd 92024", "185 Saxony Rd"), "eq")  # a zip is not a designator


class PermitIdTests(unittest.TestCase):
    key = staticmethod(identity.permit_key)

    def relation(self, a, b):
        return identity.permit_relation(identity.permit_key(a), identity.permit_key(b))

    def test_convention_19_whitespace_splits_only_between_two_id_like_words(self):
        self.assertEqual(self.relation("BP2023-1234 BP2023-1234", "BP2023-1234"), "equal")
        self.assertEqual(len(self.key("BP2023-1234 BP2023-1234")), 1)
        self.assertEqual(len(self.key("B21-100\nB21-101")), 2)
        self.assertEqual(len(self.key("ABC2024 XYZ2025")), 2)  # letters with 4 or more digits
        self.assertEqual(self.key("TR 28943 L15-"), self.key("TR 28943 L15-"))
        self.assertEqual(len(self.key("TR 28943 L15-")), 1)  # a lot id stays whole
        self.assertEqual(len(self.key("PLN 21-0519\nTM 20211711")), 2)  # a newline still splits (item 2)
        self.assertEqual(len(self.key("PLN 21-0519 TM 20211711")), 1)  # `PLN`, `TM` are not id-like words

    def test_c6_13_an_inner_letters_only_code_is_part_of_the_number(self):
        self.assertNotEqual(self.key("PDS2020-RESPRI-000289"), self.key("PDS2020-RESACC-000289"))
        self.assertEqual(self.relation("PDS2020-RESPRI-000289", "PDS2020-RESACC-000289"), "differs")
        self.assertEqual(self.relation("PDS2020-RESPRI-000289", "pds2020 resPRI 289"), "equal")  # the code between two numbers stays, spaced or hyphenated
        self.assertEqual(self.relation("PDS2020-RESPRI-000289", "PDS2020-RESPRI-289"), "equal")
        # controls: leading and trailing words still drop
        self.assertEqual(self.relation("BLDG-R-2023-01688 ADU", "BLDG-R-2023-01688"), "equal")
        self.assertEqual(self.relation("BP-2024-00110", "bp2024 110"), "equal")

    def test_c6_13_census_exception_codes_of_one_house_drop(self):
        """Fresno: ids differing only in the code share an address, so the code is a record-type label."""
        def rec(address, tracking, year="2023"):
            return {**record(address), "YEAR": year, "JURS_TRACKING_ID": tracking}
        frame = [rec("12 OAK ST", "BP2023-SDBP-000289"), rec("12 OAK ST", "BP2023-MSFN-000289", "2024")]
        context = identity.build_context(frame)
        a, b = identity.permit_key("BP2023-SDBP-000289", context.projects_of(frame[0])), \
            identity.permit_key("BP2023-MSFN-000289", context.projects_of(frame[1]))
        self.assertEqual(identity.permit_relation(a, b), "equal")
        # control: the same codes on different addresses stay distinct (San Diego)
        other = [rec("12 OAK ST", "BP2023-SDBP-000289"), rec("14 ELM ST", "BP2023-MSFN-000289", "2024")]
        context = identity.build_context(other)
        a, b = identity.permit_key("BP2023-SDBP-000289", context.projects_of(other[0])), \
            identity.permit_key("BP2023-MSFN-000289", context.projects_of(other[1]))
        self.assertEqual(identity.permit_relation(a, b), "differs")

    def test_c6_14_ids_in_free_text_project_names(self):
        key = identity._project_name_key
        self.assertEqual(key("Courtyards at Cottonwood (Affordable Units) (PEN19-0110)", ()), self.key("PEN19-0110"))
        self.assertEqual(key("Phase 1-4 Townes DEV2020-00180", ()), self.key("DEV2020-00180"))
        self.assertEqual(key("Buildings 1-4", ()), ())  # digits-only words are not ids
        self.assertEqual(key("Oak Commons", ()), ())

    def test_census_numeric_form_collisions_are_one_token(self):
        """Paradise `BP25-00059` and `BP-SFR-25-0059` are both 202559 after item 2's year rule; their prefixes (`BP`,
        `BPSFR`) differ, so across two addresses rule 3 reads them as different series (S4 task 3), and only the same
        prefix makes a project number."""
        def rec(address, tracking):
            return {**record(address), "JURS_TRACKING_ID": tracking}
        frame = [rec("5369 HARRISON RD", "BP25-00059"), rec("6274 FOREST LN", "BP-SFR-25-0059")]
        context = identity.build_context(frame)
        for row in frame:
            self.assertTrue(identity.permit_key(row["JURS_TRACKING_ID"], context.projects_of(row)))
        same = [rec("5369 HARRISON RD", "BP25-00059"), rec("6274 FOREST LN", "BP-25-0059")]
        context = identity.build_context(same)
        for row in same:
            self.assertEqual(identity.permit_key(row["JURS_TRACKING_ID"], context.projects_of(row)), ())
        control = [rec("5369 HARRISON RD", "BP25-00059"), rec("5369 HARRISON RD", "BP-SFR-25-0059")]
        self.assertFalse(identity.build_context(control).project_numbers)


class IntersectionTests(unittest.TestCase):
    def pair(self, apn_a, apn_b, address="SEC LIMONITE AVE AND SCHOLAR WAY", permit=""):
        a = {**record(address, permit=permit, apn=apn_a), "YEAR": "2023"}
        b = {**record(address, permit=permit, apn=apn_b), "YEAR": "2024"}
        return identity.relate(a, b, identity.Context())

    def test_c6_16_different_apns_at_an_intersection_are_evidence_of_two(self):
        """Eastvale SEC Limonite Ave and Scholar Way: 65 lots mapped one-to-one to APNs."""
        relation = self.pair("152-111-001", "152-111-002")
        self.assertEqual((relation.verdict, relation.evidence), ("TWO_UNITS", ("intersection_parcels_differ",)))
        self.assertEqual(self.pair("152-111-001", "152-111-001").verdict, "SAME")
        self.assertEqual(self.pair("152-111-001", "").verdict, "SAME")  # a missing parcel is no evidence
        # control: a house-number address with different APNs stays NEAR (parcels may be wrong)
        a = {**record("12 MAIN ST", apn="152-111-001"), "YEAR": "2023"}
        b = {**record("12 MAIN ST", apn="152-111-002"), "YEAR": "2024"}
        self.assertEqual(identity.relate(a, b, identity.Context()).verdict, "NEAR")

    def test_c6_3_an_intersection_with_a_project_number_id_is_unlabeled(self):
        """Lake Los Angeles 700319 / 702613: identical rows, project-number id, intersection address."""
        base = source(2025, "Vac / Newmont Avenue / 172nd Street E,, Lake Los Angeles", permit="2025-05-01",
                      JURS_TRACKING_ID="RPPL2025001319")
        others = [source(2025, f"{n} ELM ST", permit="2025-05-02", JURS_TRACKING_ID="RPPL2025001319")
                  for n in (1, 2)]  # the id sits on two addresses: a project number
        log = run([base, base, *others]).verification
        flagged = {r["src"] for r in log if r["rule"] == "unlabeled_identical_row"}
        removed = {r["src"] for r in log if r["action"] == "row_deduplicated"}
        self.assertEqual((flagged >= {1, 2}, 2 in removed), (True, False))
        log = run([base, base]).verification  # control: an id on one address is a permit, so the copy merges
        self.assertEqual({r["src"] for r in log if r["action"] == "row_deduplicated"}, {2})


class NotesDesignatorTests(unittest.TestCase):
    """rule 3 (narrowed): a NOTES designator is the record's unit only when its address has none and the other
    record carries a designator in its NOTES or address."""

    def address(self, address_a, notes_a, address_b, notes_b):
        a = {**record(address_a, permit="BC22-00038", notes=notes_a), "YEAR": "2023"}
        b = {**record(address_b, permit="BC22-00038", notes=notes_b), "YEAR": "2024"}
        return identity.relate(a, b, identity.Context())

    def test_both_records_carry_a_notes_designator(self):
        """Costa Mesa 968 Mission Dr: two ADUs on one permit, `B101` and `B102`."""
        relation = self.address("968 Mission Dr", "B101", "968 Mission Dr", "B102")
        self.assertEqual((relation.components["address"], relation.verdict), ("unit_ne", "NEAR"))
        self.assertEqual(self.address("968 Mission Dr", "Unit 101", "968 Mission Dr", "Unit 111")
                         .components["address"], "unit_ne")
        self.assertEqual(self.address("968 Mission Dr", "B101", "968 Mission Dr", "B101").components["address"], "eq")

    def test_one_notes_designator_against_an_address_designator(self):
        self.assertEqual(self.address("968 Mission Dr", "B101", "968 Mission Dr, Unit B101", "").components["address"], "eq")
        self.assertEqual(self.address("968 Mission Dr", "B101", "968 Mission Dr, Unit B102", "").components["address"],
                         "unit_ne")
        self.assertEqual(self.address("968 Mission Dr", "BLDG 8", "968 Mission Dr Bldg 8", "").components["address"], "eq")

    def test_narrowing_one_sided_and_of_m_notes(self):
        self.assertEqual(self.address("968 Mission Dr", "Unit 130", "968 Mission Dr", "Unit 130 of 135")
                         .components["address"], "eq")
        self.assertEqual(self.address("968 Mission Dr", "Unit 130", "968 Mission Dr", "").components["address"], "eq")
        self.assertEqual(self.address("968 Mission Dr", "Unit 130", "968 Mission Dr", "Kitchen remodel")
                         .components["address"], "eq")
        self.assertEqual(self.address("968 Mission Dr", "Unit Mix", "968 Mission Dr, Unit A", "").components["address"],
                         "umiss")  # `Unit Mix` is not a designator
        self.assertEqual(self.address("968 Mission Dr, Unit A", "B101", "968 Mission Dr, Unit A", "").components["address"], "eq")


class OneHouseEnteredTwiceTests(unittest.TestCase):
    """rule 3: (a) planning against building, (b) the same permit twice in one filing, with their limits."""

    def rec(self, *, juris="ALBANY", tracking, address="1109 EVELYN AVE", year="2023", **kw):
        return {**record(address, permit=tracking), "JURIS_NAME": juris, "YEAR": year, **kw}

    def relate(self, a, b):
        return identity.relate(a, b, identity.build_context([a, b]))

    def test_a_planning_against_building_is_one_unit(self):
        for juris, address, planning, building in (
                ("ALBANY", "1109 EVELYN AVE", "20-056", "20210215 A"),
                ("ALBANY", "920 RAMONA AVE", "21-051", "20220419"),
                ("BRADBURY", "11 DEODAR LN", "AR 15-010", "BPC 4134")):
            with self.subTest(address=address):
                a = self.rec(juris=juris, address=address, tracking=planning, year="2023")
                b = self.rec(juris=juris, address=address, tracking=building, year="2024")
                for left, right in ((a, b), (b, a)):
                    relation = self.relate(left, right)
                    self.assertEqual((relation.verdict, relation.entry_rule), ("SAME", "planning_vs_building"))

    def test_a_limits(self):
        def pair(tracking_a, tracking_b, juris="ALBANY", **override):
            a = self.rec(juris=juris, tracking=tracking_a, year="2023")
            b = {**self.rec(juris=juris, tracking=tracking_b, year="2024"), **override}
            return self.relate(a, b)
        self.assertEqual(pair("20-056", "21-051").entry_rule, "")  # two planning cases stay two
        self.assertEqual(pair("20210215 A", "20220419").entry_rule, "")  # two building permits
        self.assertEqual(pair("20-056", "20210215 A", UNIT_CAT="ADU").entry_rule, "")  # category differs
        self.assertEqual(pair("20-056", "20210215 A", BP_ISSUE_DT1="2025-05-06",
                         ENT_APPROVE_DT1="2025-05-06").entry_rule, "")  # no shared event
        self.assertEqual(pair("20-056", "20210215 A", NO_BUILDING_PERMITS="2",
                         NO_ENTITLEMENTS="2").entry_rule, "")  # count not 1
        self.assertEqual(pair("20-056", "20210215 A", STREET_ADDRESS="1111 EVELYN AVE").entry_rule, "")
        self.assertEqual(pair("21-00247", "24-00011", juris="BIG BEAR LAKE").entry_rule, "")  # both building
        self.assertEqual(pair("20-056", "1109 EVELYN AVE LOT 2: R-NEW").entry_rule, "")  # an address is not an id
        self.assertEqual(pair("20-056", "20210215 A", STREET_ADDRESS="1109 EVELYN AVE UNIT B").entry_rule, "")  # designator
        self.assertEqual(pair("20-056", "20210215 A").entry_rule, "planning_vs_building")  # the control holds

    def test_a_prefix_edge_case_marks_a_planning_prefix(self):
        """PX1: Rule 3 reads which prefixes are planning from the `prefix` edge cases; a prefix no case lists is building."""
        case = {"id": "1", "old_ids": [], "category": "prefix", "jurisdiction": "ALBANY", "prefix": "QQ",
                "example": "QQ20-056", "class": "PLANNING", "basis": "D", "evidence": "e", "url": [], "records": []}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "edge_cases.json"
            path.write_text(json.dumps({"edge_cases": [case]}), encoding="utf-8")
            with mock.patch.object(identity, "EDGE_CASES_PATH", path), mock.patch.object(identity, "_PLANNING_KEYS", None):
                def pair(planning):
                    return self.relate(self.rec(tracking=planning, year="2023"),
                                       self.rec(tracking="20210215 A", year="2024")).entry_rule
                self.assertEqual(pair("QQ20-056"), "planning_vs_building")  # listed
                self.assertEqual(pair("ZZ20-056"), "")  # unlisted stays building

    def test_a_shared_completion_lifts_the_stage_conflict_limit(self):
        """rule 3 (Revision 123): one structure completes once. Bradbury 11 Deodar Ln: completion 2025-03-06 on both, permit
        dates differ; the pair merges. Without the shared completion the differing permit dates keep it two (Los Altos)."""
        stages = identity.STAGES
        _, permit_date, permit_count = stages["permit"]
        _, done_date, done_count = stages["completion"]

        def pair(completion_a, completion_b):
            a = self.rec(juris="BRADBURY", address="11 DEODAR LN", tracking="AR 15-010", year="2025",
                         **{permit_date: "2016-01-05", permit_count: "1", done_date: completion_a, done_count: "1"})
            b = self.rec(juris="BRADBURY", address="11 DEODAR LN", tracking="BPC 4134", year="2025",
                         **{permit_date: "2025-02-13", permit_count: "1", done_date: completion_b, done_count: "1"})
            return self.relate(a, b)
        self.assertEqual(pair("2025-03-06", "2025-03-06").entry_rule, "planning_vs_building")
        self.assertEqual(pair("2025-03-06", "2025-04-01").entry_rule, "")

    def test_b_same_permit_twice_in_one_filing_is_one_unit(self):
        """Lake County 4975 Soda Bay Rd: BLD22-00022 twice, APN damaged on one record."""
        a = self.rec(juris="LAKE COUNTY", address="4975 SODA BAY RD", tracking="BLD22-00022", year="2024", APN="008-027-24")
        b = {**a, "APN": "008-028-25"}
        relation = self.relate(a, b)
        self.assertEqual((relation.verdict, relation.entry_rule), ("NEAR", "same_permit_twice"))
        self.assertNotIn("both_in_filing", relation.evidence)

    def test_b_limits(self):
        base = self.rec(juris="LAKE COUNTY", address="4975 SODA BAY RD", tracking="BLD22-00022", year="2024", APN="008-027-24")
        other = {**base, "APN": "008-028-25"}
        # attached housing on different valid parcels: one permit covers units on their own lots
        for cat in ("SFA", "2 to 4", "5+"):
            relation = self.relate({**base, "UNIT_CAT": cat}, {**other, "UNIT_CAT": cat})
            self.assertEqual((relation.verdict, relation.entry_rule), ("TWO_UNITS", ""), cat)
        # ... but attached housing on one parcel is still the same house
        self.assertEqual(self.relate({**base, "UNIT_CAT": "SFA"}, {**base, "UNIT_CAT": "SFA", "TENURE": "Renter"}).entry_rule,
                         "same_permit_twice")
        # different scopes in NOTES or PROJECT_NAME
        for notes_a, notes_b in (("JADU", "ADU"), ("682 SF new ADU", "900 SF new ADU"),
                                 ("NEW CONSTRUCTION 682 SF ADU", "RESIDENTIAL ADDITION TO ADD NEW MASTER BEDROOM")):
            relation = self.relate({**base, "NOTES": notes_a}, {**other, "NOTES": notes_b})
            self.assertEqual((relation.verdict, relation.entry_rule), ("TWO_UNITS", ""), (notes_a, notes_b))
        relation = self.relate({**base, "PROJECT_NAME": "JADU"}, {**other, "PROJECT_NAME": "ADU"})
        self.assertEqual(relation.verdict, "TWO_UNITS")
        # an id that is the street address or has the shape of a parcel number is not a permit id
        for token in ("4975 SODA BAY RD", "6313-022-001", "4975 SODA BAY RD LOT 3"):
            relation = self.relate({**base, "JURS_TRACKING_ID": token}, {**other, "JURS_TRACKING_ID": token})
            self.assertEqual((relation.verdict, relation.entry_rule), ("TWO_UNITS", ""), token)
        # different filings are not (b) at all
        relation = self.relate(base, {**other, "YEAR": "2025"})
        self.assertEqual(relation.entry_rule, "")

    def test_the_merge_counts_the_shared_event_once_and_logs_every_real_conflict(self):
        a = source(2024, "4975 SODA BAY RD", permit="2024-05-01", JURIS_NAME="LAKE COUNTY", JURS_TRACKING_ID="BLD22-00022",
                   APN="008-027-24", PROJECT_NAME="Soda Bay", TENURE="Owner", NOTES="")
        b = {**a, "APN": "008-028-25", "PROJECT_NAME": "", "TENURE": "Renter", "NOTES": "second entry"}
        result = run([a, b])
        blanked = [(r["src"], r["rule"]) for r in result.verification if r["action"] == "stage_blanked"]
        self.assertEqual(blanked, [(2, "duplicate_entry")])
        logged = {(r["source"], r["stage"], r["value_as_entered"]) for r in result.typos
                  if r["kind"] == "duplicate_entry_conflict"}
        self.assertEqual({v for _, _, v in logged}, {"008-028-25", "Renter"})  # a blank on one side is no conflict
        self.assertEqual({src for src, _, _ in logged}, {2})
        # control: without the conflict-free shape (different filing) nothing is logged
        control = run([a, {**b, "YEAR": "2025"}])
        self.assertEqual([r for r in control.typos if r["kind"] == "duplicate_entry_conflict"], [])


class TriangleTests(unittest.TestCase):
    """rule 9: a record linked to two records that are two projects belongs to exactly one."""

    def rows(self, a_value="2021-05-01", **a_fields):
        a = source(2021, "12 MAIN ST", ent="2021-05-01" if a_value is None else a_value, JURS_TRACKING_ID="X-100/Y-200", **a_fields)
        b = source(2022, "12 MAIN ST", ent="2021-05-01", JURS_TRACKING_ID="X-100")
        c = source(2022, "12 MAIN ST", ent="2022-07-01", JURS_TRACKING_ID="Y-200")
        return [a, b, c]

    def test_c6_15_the_record_belongs_to_the_partner_with_its_stage_event(self):
        log = run(self.rows()).verification
        flags = {(r["src"], r["rule"]) for r in log if r["action"] == "record_flagged"}
        self.assertNotIn((1, "several_in_year_owners"), flags)  # C is not A's owner: B (same event) is
        self.assertNotIn((3, "several_in_year_owners"), flags)
        blanked = {(r["src"], r["rule"], r["related_src"]) for r in log if r["action"] == "stage_blanked"}
        self.assertIn((2, "owned_elsewhere", 1), blanked)  # B is A's partner: B's copy of the event is blanked

    def test_c6_15_the_pair_is_two_units_in_the_first_place(self):
        a, b, c = self.rows()
        relations = identity.build_row_identity(pd.DataFrame([a, b, c], columns=SOURCE_COLUMNS,
                                                             dtype="string[pyarrow]")).relations
        self.assertEqual({k: v.verdict for k, v in relations.items()},
                         {(1, 2): "SAME", (1, 3): "SAME", (2, 3): "TWO_UNITS"})


class CarmelTests(unittest.TestCase):
    def test_j1_groups_take_near_links_without_evidence(self):
        """Carmel Casanova 7 NW Ocean Avenue (Lot 1): 1~2 SAME, 2~3 SAME, 1~3 NEAR (parcel), all off-year, two
        values. P6 rule 5 counts the earliest filing's copy once (before: 2020 and 2021 both counted)."""
        def row(year, apn, prior, date):  # the real PRIOR_APN values: the 2022 row's prior APN is the 2023 row's APN
            return source(year, "Casanova 7 NW Ocean Avenue (Lot 1)", ent=date, JURIS_NAME="CARMEL",
                          JURS_TRACKING_ID="BP 20-515", APN=apn, PRIOR_APN=prior, UNIT_CAT="ADU")
        log = run([row(2023, "010-251-003-000", "010-251-003-000", "2021-03-11"),
                   row(2022, "010-251-036", "010-251-003", "2021-03-11"),
                   row(2021, "010-251-036", "010-251-036", "2020-03-11")]).verification
        entitlement = {(r["src"], r["action"], r["rule"], r["destination_year"]) for r in log if r["stage"] == "entitlement"}
        self.assertEqual(entitlement, {(1, "stage_blanked", "conflict_all_off_year", None),
                                       (2, "stage_blanked", "conflict_all_off_year", None),
                                       (3, "stage_relocated", "conflict_all_off_year", 2020)})


class AddressListTests(unittest.TestCase):
    def test_a_semicolon_list_is_read_by_its_first_address(self):
        """Los Angeles 6263 Topanga Canyon Blvd: `6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD`."""
        parsed = identity._parse_address("6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD")
        self.assertEqual((parsed.numbers, parsed.direction, parsed.name, parsed.suffix),
                         (frozenset({"6263"}), "N", ("TOPANGA", "CANYON"), "BLVD"))
        self.assertEqual(identity.address_relation("6263 TOPANGA CANYON BLVD", "6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD"), "pre")

    def test_r7_links_a_directional_list_address_to_the_plain_street(self):
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        project = gran["filing_row"](2018, 100, quantity=10, apn="2146001025", address="6263 TOPANGA CANYON BLVD")
        other = gran["filing_row"](2021, 200, quantity=1, apn="2146001025",
                                   address="6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD")
        self.assertTrue(gran["resolve"]([project, other])[3].groups)


class GroupOrderTests(unittest.TestCase):
    """P6 grouping does not depend on file order; a record that fits several groups joins by rank."""

    @staticmethod
    def division_court_rows():
        """Hemet 1346 Division Ct (eight real records, file order): one SFR and one ADU, entitlement 2021-07-08.
        Row 8 is the 2022 ADU record miscoded `SFD`."""
        def row(year, kind, category):
            sfr = kind == "SFR"
            return source(year, "1346 DIVISION COURT", ent="2021-07-08", permit="2022-05-05" if sfr else "2022-03-03",
                          completion="2022-05-11" if sfr else "2022-09-14", JURIS_NAME="HEMET", CNTY_NAME="Riverside",
                          APN="464-340-019", PRIOR_APN="464-300-001", PROJECT_NAME="B2203-148",
                          JURS_TRACKING_ID=kind, UNIT_CAT=category, TENURE="Owner")
        return [row(2023, "ADU", "ADU"), row(2023, "SFR", "SFD"), row(2024, "ADU", "ADU"), row(2024, "SFR", "SFD"),
                row(2025, "ADU", "ADU"), row(2025, "SFR", "SFD"), row(2022, "SFR", "SFD"), row(2022, "ADU", "SFD")]

    @staticmethod
    def counted(log, stage="entitlement"):
        return sorted((r["destination_year"] for r in log if r["stage"] == stage and r["action"] == "stage_relocated"),
                      key=str)

    def test_division_court_counts_two_entitlements(self):
        log = run(self.division_court_rows()).verification
        self.assertEqual(self.counted(log), [2021, 2021])

    def test_the_result_does_not_depend_on_file_order(self):
        import random
        rows = self.division_court_rows()
        baseline = self.counted(run(rows).verification)
        orders = [list(reversed(range(8)))] + [random.Random(seed).sample(range(8), 8) for seed in range(10)]
        for order in orders:
            with self.subTest(order=order):
                shuffled = [rows[i] for i in order]
                log = run(shuffled).verification
                self.assertEqual(self.counted(log), baseline)
                for stage in ("permit", "completion"):
                    self.assertEqual(self.counted(log, stage), self.counted(run(rows).verification, stage))


class Round4Tests(unittest.TestCase):
    """Engine round 4 (rule 3 reworded, rule 9 reworded, rule 3 in rule 10)."""

    def rec(self, **kw):
        base = {**record("523 Devonshire Dr"), "JURIS_NAME": "OXNARD", "YEAR": "2024", "UNIT_CAT": "ADU",
                "APN": "200-0-143-260"}
        return {**base, **kw}

    def test_b_requires_equal_id_sets_not_overlapping_ones(self):
        """Oxnard 523 Devonshire Dr: planning `23-131-44` and `23-131-45` on one building permit `23-1448`."""
        a = self.rec(JURS_TRACKING_ID="23-131-44 | 23-1448")
        b = self.rec(JURS_TRACKING_ID="23-131-45 | 23-1448")
        relation = identity.relate(a, b, identity.build_context([a, b]))
        self.assertEqual(relation.entry_rule, "")
        control = identity.relate(self.rec(JURS_TRACKING_ID="23-1448 | 23-131-44"), self.rec(JURS_TRACKING_ID="23-131-44 | 23-1448"),
                                  identity.build_context([]))
        self.assertEqual(control.entry_rule, "same_permit_twice")  # equal sets, other order
        rows = [source(2024, "523 Devonshire Dr", ent="2023-03-02", permit="2024-04-18", JURIS_NAME="OXNARD",
                       JURS_TRACKING_ID=t, APN="200-0-143-260", UNIT_CAT="ADU", TENURE="Renter")
                for t in ("23-131-44 | 23-1448", "23-131-45 | 23-1448")]
        log = run(rows).verification
        self.assertEqual([r for r in log if r["rule"] == "duplicate_entry"], [])  # both ADUs stay counted

    def test_a_blank_is_not_a_conflict_and_equal_values_after_normalization_are_not_either(self):
        """Manteca Cerri Unit: the same permit, address and APN entered with the permit stage, and again with
        the completion. The blank completion date on the first entry is not a conflict."""
        def row(**kw):
            return source(2022, "1973 SHIMA AVE MANTECA 95337", permit="2022-05-05", JURIS_NAME="MANTECA",
                          JURS_TRACKING_ID="2022-00001772", APN="26805007", PROJECT_NAME="CERRI UNIT 2", TENURE="Owner", **kw)
        first, second = row(), row(completion="2022-11-21")
        second.update({"PROJECT_NAME": "cerri unit 2 ", "APN": "268-050-07"})  # case, spacing and APN format only
        logged = [(r["source"], r["value_as_entered"]) for r in run([first, second]).typos
                  if r["kind"] == "duplicate_entry_conflict"]
        self.assertEqual(logged, [])
        second.update({"APN": "268-050-99", "TENURE": ""})
        logged = {(r["source"], r["value_as_entered"]) for r in run([first, second]).typos
                  if r["kind"] == "duplicate_entry_conflict"}
        self.assertEqual(logged, {(2, "268-050-99")})  # a real APN difference is logged; a blank TENURE is not

    def test_c6_15_ownership_is_decided_per_record_not_per_stage(self):
        """Albany 510 San Carlos: 154336~724628 SAME, 154336~614171 NEAR, 614171~724628 TWO_UNITS, and 724628 has
        no entitlement cell. 154336 belongs to 724628, so neither it nor 614171 is flagged."""
        a = source(2022, "510 SAN CARLOS AVE", ent="2022-12-16", JURIS_NAME="ALBANY", JURS_TRACKING_ID="", UNIT_CAT="SFD")
        b = source(2023, "510 SAN CARLOS AVE", ent="2023-07-06", JURIS_NAME="ALBANY", JURS_TRACKING_ID="230416", UNIT_CAT="ADU")
        c = source(2025, "510 SAN CARLOS AVE", permit="2025-02-02", JURIS_NAME="ALBANY", JURS_TRACKING_ID="20230857", UNIT_CAT="SFD")
        log = run([a, b, c]).verification
        flags = {(r["src"], r["rule"]) for r in log if r["action"] == "record_flagged"}
        self.assertNotIn((1, "several_in_year_owners"), flags)
        self.assertNotIn((2, "several_in_year_owners"), flags)

    def test_c6_15_unrelated_partners_are_two_projects_and_the_designator_ranks_before_events(self):
        """Torch St: A (no designator unit) is NEAR/SAME with units B and C that are UNRELATED... the partner
        carrying A's designator owns it although the other shares more stage events."""
        def row(year, designator, ent, permit=""):
            return source(year, f"12770 TORCH ST{designator}", ent=ent, permit=permit, JURIS_NAME="BALDWIN PARK",
                          JURS_TRACKING_ID="", UNIT_CAT="SFD")
        a = row(2022, " UNIT A", "2022-03-01", "2022-04-01")
        b = row(2023, " UNIT A", "2022-03-02")   # same designator, fewer shared events (none)
        c = row(2023, " UNIT B", "2022-03-01", "2022-04-01")  # other designator, two shared events
        relations = identity.build_row_identity(pd.DataFrame([a, b, c], columns=SOURCE_COLUMNS, dtype="string[pyarrow]")).relations
        self.assertEqual(relations[(1, 2)].components["address"], "eq")
        self.assertTrue(relations[(1, 2)].designator_equal)
        self.assertFalse(relations[(1, 3)].designator_equal)

    def test_r7_project_number_link_uses_project_name_ids(self):
        """Moreno Valley The Courtyards: `(PEN19-0110)` inside PROJECT_NAME is the project number the project
        row carries as its tracking id."""
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        name = "The Courtyards at Cottonwood (Affordable Units) (PEN19-0110)"
        project = filing_row(2021, 100, quantity=80, address="MORENO VALLEY", permit="PEN19-0110/BFR20-0061")
        units = [filing_row(2022, n, project=name, address=f"2{n}0 COTTONWOOD AVE", permit=f"X-23-{n}") for n in (45, 47, 49)]
        self.assertTrue(resolve_gran([project, *units])[3].groups)


class SurvivorTests(unittest.TestCase):
    """Identical rows: the survivor is the one whose coordinate pair recurs in another filing of the unit,
    else the first copy (conventions after T0f). Pins the engine's behaviour on the Oso Ave shape."""

    def rows(self, recurring_point):
        first = {**source(2024, "7320-7322 N OSO AVE", permit="2024-03-29", JURIS_NAME="LOS ANGELES", APN="2114012005",
                          JURS_TRACKING_ID="24016-20000-06390"), "LATITUDE": "34.052238", "LONGITUDE": "-118.243344"}
        second = {**first, "LATITUDE": "34.244263", "LONGITUDE": "-118.575391"}
        later = {**first, "YEAR": "2025", "LATITUDE": recurring_point[0], "LONGITUDE": recurring_point[1]}
        return [first, second, later]

    def test_the_recurring_coordinate_decides_per_unit(self):
        removed = lambda rows: {r["src"] for r in run(rows).verification if r["action"] == "row_deduplicated"}
        self.assertEqual(removed(self.rows(("34.244263", "-118.575391"))) & {1, 2}, {1})  # the second recurs: it stays
        self.assertEqual(removed(self.rows(("34.052238", "-118.243344"))) & {1, 2}, {2})  # the first recurs: it stays
        self.assertEqual(removed(self.rows(("1.0", "2.0"))) & {1, 2}, {2})  # none recurs: the first copy stays


class NeverComparedPartnersTests(unittest.TestCase):
    def test_c6_15_a_pair_never_compared_is_related_on_demand(self):
        """A is SAME with B and C. B and C were never compared by blocking (their relation is absent) but relate
        as SAME, so they are one project: A keeps both links and both copies are blanked against A."""
        rows = [source(2021, "12 MAIN ST", ent="2021-05-01", JURS_TRACKING_ID="X-100"),
                source(2022, "12 MAIN ST", ent="2021-05-01", JURS_TRACKING_ID="X-100"),
                source(2023, "12 MAIN ST", ent="2021-05-01", JURS_TRACKING_ID="X-100")]
        prefilter = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        cells = engine.build_cells(prefilter)
        evidence = engine.build_row_identity(prefilter)
        self.assertEqual(evidence.relations[(2, 3)].verdict, "SAME")
        del evidence.relations[(2, 3)]  # as if blocking never compared them
        row_rules = engine.resolve_rows(prefilter, cells, evidence)
        actions = engine.resolve_cells(cells, evidence, row_rules)
        self.assertEqual({src: (a.action, a.rule) for (src, stage), a in actions.items()},
                         {1: ("keep", "in_year_owner"), 2: ("blank", "owned_elsewhere"), 3: ("blank", "owned_elsewhere")})
        # control: a pair that is really two projects (disjoint permits in one filing) still costs A a link
        rows[0]["JURS_TRACKING_ID"], rows[1]["JURS_TRACKING_ID"], rows[2]["JURS_TRACKING_ID"] = "Y-1/Z-2", "Y-1", "Z-2"
        prefilter = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        evidence = engine.build_row_identity(prefilter)
        evidence.relations.pop((2, 3), None)
        actions = engine.resolve_cells(engine.build_cells(prefilter), evidence,
                                       engine.resolve_rows(prefilter, engine.build_cells(prefilter), evidence))
        self.assertEqual(sorted(a.rule for a in actions.values()).count("owned_elsewhere"), 1)


class Round5Tests(unittest.TestCase):
    """rule 3 aligned with the reference (Revision 107)."""
    rec = staticmethod(lambda **kw: {**record("4975 SODA BAY RD", permit="BLD22-00022"), "JURIS_NAME": "LAKE COUNTY",
                                     "YEAR": "2024", "APN": "008-027-24", **kw})

    def rule(self, a, b):
        return identity.relate(a, b, identity.build_context([a, b])).entry_rule

    def test_b_does_not_apply_when_a_stage_holds_different_dates_or_counts(self):
        a, b = self.rec(), self.rec(APN="008-028-25")
        self.assertEqual(self.rule(a, b), "same_permit_twice")
        self.assertEqual(self.rule(a, {**b, "BP_ISSUE_DT1": "2025-05-09"}), "")  # permit date differs
        self.assertEqual(self.rule(a, {**b, "CO_ISSUE_DT1": "2025-06-01", "NO_OTHER_FORMS_OF_READINESS": "1"}),
                         "same_permit_twice")  # a stage present on one record only is fine
        self.assertEqual(self.rule({**a, "CO_ISSUE_DT1": "2025-06-01", "NO_OTHER_FORMS_OF_READINESS": "1"},
                                   {**b, "CO_ISSUE_DT1": "2025-06-01", "NO_OTHER_FORMS_OF_READINESS": "2"}), "")  # count differs

    def test_b_does_not_apply_when_both_notes_are_non_blank_and_different(self):
        a, b = self.rec(NOTES="first entry"), self.rec(APN="008-028-25", NOTES="second entry")
        self.assertEqual(self.rule(a, b), "")
        self.assertEqual(self.rule(a, {**b, "NOTES": "FIRST entry "}), "same_permit_twice")  # equal after normalization
        self.assertEqual(self.rule(a, {**b, "NOTES": ""}), "same_permit_twice")  # blank on one side

    def test_a_parcel_shaped_id_is_groups_of_three_to_four_digits(self):
        ctx = identity.Context()
        tokens = lambda tracking: [t for t, _ in identity._entry_tokens(self.rec(JURS_TRACKING_ID=tracking), ctx)]
        self.assertEqual(tokens("6313-022-001"), [])
        self.assertEqual(tokens("23-131-44"), ["23-131-44"])
        self.assertEqual(tokens("2021-0123"), ["2021-0123"])
        self.assertEqual(tokens("1234567890"), ["1234567890"])  # a bare digit run is a permit id (Bakersfield `1800002036`)

    def test_an_address_list_reads_as_its_first_address_and_r7_keeps_all_numbers(self):
        listed = "7320-7322 N OSO AVE; 7320-7324 N OSO AVE"
        self.assertEqual(identity.address_relation(listed, "7320-7322 N OSO AVE"), "eq")
        self.assertEqual(identity.address_relation(listed, "7320-7324 N OSO AVE"), "ne")
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        project = gran["filing_row"](2024, 100, quantity=10, apn="2114012005", address=listed)
        unit = gran["filing_row"](2023, 200, apn="2114012006", address="7324 N OSO AVE")
        self.assertTrue(gran["resolve"]([project, unit])[3].groups)  # 7324 is in the second range of the list

    def test_richmond_5800_tehama_a_trailing_house_number_with_a_letter_is_a_designator(self):
        """Richmond 267384 (`5800 TEHAMA AVE`, `PLN20-060`) vs 259620 (`5800 TEHAMA AVE 5800A`, `B20-00547`)."""
        self.assertEqual(identity.address_relation("5800 TEHAMA AVE", "5800 TEHAMA AVE 5800A"), "umiss")
        self.assertEqual(identity.address_relation("5800 TEHAMA AVE 5800B", "5800 TEHAMA AVE 5800A"), "unit_ne")
        a = {**record("5800 TEHAMA AVE", permit="PLN20-060"), "JURIS_NAME": "RICHMOND", "YEAR": "2020", "UNIT_CAT": "ADU"}
        b = {**record("5800 TEHAMA AVE 5800A", permit="B20-00547"), "JURIS_NAME": "RICHMOND", "YEAR": "2020", "UNIT_CAT": "ADU"}
        relation = identity.relate(a, b, identity.build_context([a, b]))
        self.assertEqual((relation.components["address"], relation.entry_rule), ("umiss", ""))
        self.assertEqual(relation.verdict, "TWO_UNITS")


class Round6Tests(unittest.TestCase):
    """Round 6: rule 3 (3 digits), rule 3 scopes, convention 15 (Revision 108)."""

    def test_c6_14_a_project_name_word_is_an_id_only_with_letters_and_three_digits(self):
        key = identity._project_name_key
        for name in ("CANTERA rule 7 PHASE 10; Plan 2CR; Lot #70", "MIXED USE ESCAYA/OR VLG 3 MU-2",
                     "INDIGO OR VLG 3/ESCAYA R-13", "CAMBRIA OR VLG2 R-18A(D)", "Phase 2B"):
            self.assertEqual(key(name, ()), (), name)
        self.assertEqual(key("The Courtyards (PEN19-0110)", ()), identity.permit_key("PEN19-0110"))
        self.assertEqual(key("Cottonwood B2207-232", ()), identity.permit_key("B2207-232"))

    def test_c6_14_zoning_codes_do_not_link_r7_or_enter_the_census(self):
        """Chula Vista `930-998 CAMINO CANTERA` permits against project row 338325 (`MU-2`)."""
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        project = filing_row(2021, 100, quantity=42, project="MIXED USE ESCAYA/OR VLG 3 MU-2",
                             address="1972 VIA BUENA", permit="BR17-0064")
        units = [filing_row(2022, n, quantity=2, project=f"ESCAYA rule 7 PHASE 10; Lot #{n}",
                            address=f"{n} CAMINO CANTERA", permit=f"BR18-{n}") for n in (930, 940, 950)]
        self.assertFalse(resolve_gran([project, *units])[3].groups)
        context = identity.build_context([{**record(f"{n} CAMINO CANTERA"), "PROJECT_NAME": "ESCAYA rule 7"} for n in (1, 2)])
        self.assertEqual(context.project_numbers, {})

    def test_b_scopes_only_jadu_on_one_side_against_adu_on_the_other_differ(self):
        base = {**record("690 COVE DR", permit="24-00169"), "JURIS_NAME": "BIG BEAR LAKE", "YEAR": "2025",
                "UNIT_CAT": "ADU", "APN": "030602104"}
        def rule(name_a, name_b):
            a, b = {**base, "PROJECT_NAME": name_a}, {**base, "APN": "306021040000", "PROJECT_NAME": name_b}
            return identity.relate(a, b, identity.build_context([a, b])).entry_rule
        self.assertEqual(rule("ADU/JADU Permit", "RES-ADU"), "same_permit_twice")
        self.assertEqual(rule("JADU", "ADU"), "")
        self.assertEqual(rule("ADU", "JADU Permit"), "")

    def test_convention_15_a_parenthesized_description_drops(self):
        rel = identity.address_relation
        self.assertEqual(rel("1021 W NORTH ST, B", "1021 W NORTH ST B (Second Unit)"), "eq")
        self.assertEqual(rel("123 MAIN ST (Unit Mix)", "123 MAIN ST"), "eq")
        self.assertEqual(rel("123 MAIN ST (LOT 11)", "123 MAIN ST LOT 11"), "eq")
        self.assertEqual(rel("123 MAIN ST (lot #4)", "123 MAIN ST #4"), "eq")


class Round6IsolationTests(unittest.TestCase):
    """Round 6 item 4: family 6, the rule 10 Solstice link, Baldwin Park Torch St."""

    def test_family_6_a_near_pair_is_not_a_j1_group(self):
        """Glendale 1520 Grandview Ave (22238/851735): same address and permit, different valid APNs (NEAR), off-year
        dates that differ. rule 9 is for copies of one unit; a NEAR pair is not one (P6 rules 5 and 8): each keeps its own."""
        def row(year, apn, ent):
            return source(year, "1520 GRANDVIEW AVE", ent=ent, JURIS_NAME="GLENDALE", JURS_TRACKING_ID="BCB1914239",
                          APN=apn, UNIT_CAT="ADU", TENURE="Renter")
        log = run([row(2022, "47287", "2020-08-11"), row(2020, "5629-006-018", "2019-07-18")]).verification
        entitlement = {(r["src"], r["action"], r["rule"], r["destination_year"]) for r in log if r["stage"] == "entitlement"}
        self.assertEqual(entitlement, {(1, "stage_relocated", "only_record", 2020), (2, "stage_relocated", "only_record", 2019)})

    def test_carmel_chain_still_makes_one_j1_group(self):
        """The Carmel chain (1~2 SAME, 2~3 SAME, 1~3 NEAR) is SAME-connected: rule 9 still applies."""
        CarmelTests().test_j1_groups_take_near_links_without_evidence()

    def test_an_and_list_of_house_numbers_keeps_the_last_address(self):
        parsed = identity._parse_address("7380, 7382, 7384, 7386, 7388, 7390 and 7392 Solstice Place")
        self.assertEqual(parsed.numbers, frozenset({"7380", "7382", "7384", "7386", "7388", "7390", "7392"}))
        self.assertEqual((parsed.name, parsed.suffix), (("SOLSTICE",), "PL"))
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        project = gran["filing_row"](2019, 100, quantity=7, apn="109069108-0000",
                                     address="7380, 7382, 7384, 7386, 7388, 7390 and 7392 Solstice Place")
        unit = gran["filing_row"](2020, 200, quantity=1, apn="109069108-0000", address="7378 SOLSTICE PL")
        self.assertTrue(gran["resolve"]([project, unit])[3].groups)

    def test_torch_st_units_keep_their_own_permit_cells(self):
        """Baldwin Park 12770 Torch St: units C, D, E, F share the permit date 2021-01-19 with a building-level record
        and are two units apart by designator (rule 3, rule 9)."""
        def row(year, address, apn, ent, completion=""):
            return source(year, address, ent=ent, permit="2021-01-19", completion=completion, JURIS_NAME="BALDWIN PARK",
                          JURS_TRACKING_ID="", APN=apn, UNIT_CAT="5+", TENURE="Owner")
        rows = [row(2022, "12770 Torch St D", "8550-021-056", "2018-10-10", "2022-12-13"),
                row(2022, "12770Torch St B", "8550-021-055", "2018-10-10", "2022-12-13"),  # (unit E would read as East)
                row(2023, "12770Torch St C", "8550-021-057", "2019-06-29", "2023-02-14"),
                row(2021, "12770 Torch St", "8550-005-024", "2018-10-10"),
                row(2022, "12770 Torch St F", "8550-021-054", "2018-10-10", "2022-12-13")]
        log = run(rows).verification
        permit = {r["src"]: (r["action"], r["rule"]) for r in log if r["stage"] == "permit"}
        counted = [src for src in range(1, 6) if src not in permit or permit[src][0] == "stage_relocated"]
        # four units, four permit cells: E, C and F count their own; the building-level row belongs to exactly one unit
        # (D), so D and the building row count once between them (before: C, D and E lost their cells to the building row)
        self.assertTrue({2, 3, 5} <= set(counted))
        self.assertEqual(len(counted), 4)
        self.assertEqual(len({1, 4} & set(counted)), 1)
        entitlement = {r["src"]: (r["action"], r["rule"]) for r in log if r["stage"] == "entitlement"}
        self.assertNotIn(3, {src for src, (action, _) in entitlement.items() if action == "stage_blanked"})  # C keeps 2019-06-29


class Round7Tests(unittest.TestCase):
    rel = staticmethod(identity.address_relation)

    def test_convention_12_a_street_with_only_a_locality_tail_is_missing(self):
        for a, b in (("MISSION ST, HESPERIA, CA 92345", "ASHLAND RD, LUCERNE VALLEY, CA 92356"),
                     ("IVY LN, FONTANA, CA 92335", "BANANA AVE, FONTANA, CA 92335"),
                     ("SERENITY LN FONTANA CA 92335", "SERENITY LN FONTANA CA 92335"),
                     ("VINEYARD RD, CASTRO VALLEY, CA 94546", "18564 VINEYARD RD, CASTRO VALLEY, CA 94546")):
            with self.subTest(a=a):
                self.assertEqual(self.rel(a, b), "m")
        # controls: a street with a digit of its own, or a house number, still compares
        self.assertEqual(self.rel("5TH ST, FONTANA, CA 92335", "5TH ST, FONTANA, CA 92335"), "eq")
        self.assertEqual(self.rel("HWY 173, FONTANA CA 92335", "HWY 173, FONTANA CA 92335"), "eq")
        self.assertEqual(self.rel("18564 VINEYARD RD, CASTRO VALLEY, CA 94546", "18564 VINEYARD RD"), "eq")

    def test_a_street_named_by_a_direction_keeps_its_name(self):
        self.assertEqual(self.rel("1021 W NORTH ST", "1021 NORTH ST"), "pre")
        self.assertEqual(self.rel("1021 W NORTH ST", "1021 E NORTH ST"), "ne")
        self.assertEqual(self.rel("1021 W NORTH ST", "1021 W NORTH ST"), "eq")
        self.assertEqual(self.rel("1021 NORTH ST", "1021 SOUTH ST"), "ne")
        parsed = identity._parse_address("1021 NORTH ST")
        self.assertEqual((parsed.predir, parsed.name, parsed.suffix), ("", ("NORTH",), "ST"))
        self.assertEqual(identity._parse_address("1021 N ST").name, ("N",))
        self.assertEqual(self.rel("1021 W NORTH AVE", "1021 NORTH AVENUE"), "pre")

    def test_rule_2_flags_follow_the_unit_not_the_ownership_of_other_records(self):
        """Bellflower 8740 Cedar St: 123098 and 159035 are NEAR with in-year entitlements 2022-09-12 and 2021-09-20."""
        def row(year, category, tenure, ent, count, tracking="", address="8740 Cedar St", **kw):
            return {**source(year, address, ent=ent, JURIS_NAME="BELLFLOWER", JURS_TRACKING_ID=tracking, UNIT_CAT=category,
                             TENURE=tenure, APN="7162-020-078", **kw), "NO_ENTITLEMENTS": str(count), "VLOW_INCOME_DR": str(count)}
        rows = [row(2022, "ADU", "Owner", "2022-09-12", 1, "CP-12-21-91999"),
                row(2021, "ADU", "Renter", "2021-09-20", 1),
                row(2021, "5+", "Renter", "2021-09-20", 5),
                row(2024, "5+", "Renter", "2022-09-12", 5, "CP-12-21-91998", permit="2022-09-12", completion="2024-09-25"),
                row(2019, "5+", "Renter", "2019-06-03", 5, "PC 19-07", address="8740 Cedar")]
        log = run(rows).verification
        # rule 9 (S4 task 2): the NEAR pair's entitlements, in-year 2022 and 2021 with count 1, count once at the earlier
        flags = {(r["src"], r["stage"]) for r in log if r["rule"] == "s2_1_high_likelihood"}
        self.assertIn((2, "entitlement"), flags)
        blanked = {(r["src"], r["stage"]) for r in log if r["rule"] == "s2_1_once"}
        self.assertIn((1, "entitlement"), blanked)


class Round7bTests(unittest.TestCase):
    """Convention 20 and rule 10 (Revision 110)."""

    def baldwin(self):
        def rec(address, apn):
            return {**record(address), "JURIS_NAME": "BALDWIN PARK", "UNIT_CAT": "5+", "APN": apn, "YEAR": "2022"}
        return [rec("12770 Torch St D", "8550-021-056"), rec("12770Torch St E", "8550-021-055"),
                rec("12770Torch St C", "8550-021-057"), rec("12770 Torch St F", "8550-021-054")]

    def test_convention_20_a_lone_direction_letter_is_a_unit_when_neighbours_carry_unit_letters(self):
        rows = self.baldwin()
        ctx = identity.build_context(rows)
        d, e, c = rows[0], rows[1], rows[2]
        self.assertEqual(identity.relate(d, e, ctx).components["address"], "unit_ne")  # E is a unit, like D
        self.assertEqual(identity.relate(c, e, ctx).components["address"], "unit_ne")
        self.assertEqual(identity.relate(e, {**e, "APN": "8550-021-055"}, ctx).components["address"], "eq")
        # without such neighbours the letter is a directional (convention 13)
        alone = identity.build_context([e])
        self.assertEqual(identity.relate({**e, "STREET_ADDRESS": "12770 Torch St"}, e, alone).components["address"], "pre")
        # another street's unit letters do not count
        other = [{**e, "STREET_ADDRESS": "99 Elm St C"}, e]
        self.assertEqual(identity.relate({**e, "STREET_ADDRESS": "12770 Torch St"}, e, identity.build_context(other)).components["address"], "pre")

    def test_c6_20_an_event_with_two_project_rows_is_left_to_identity(self):
        """655 West Spain St: two 5-residence rows and a 6-residence row, and a unit row."""
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        rows = [filing_row(2021, 1, quantity=5, project="West Spain Apts", address="655 W SPAIN ST BLDG 1"),
                filing_row(2022, 2, quantity=5, project="West Spain Apts", address="655 W SPAIN ST BLDG 2"),
                filing_row(2023, 3, quantity=6, project="West Spain Apts", address="655 W SPAIN ST BLDG 3"),
                filing_row(2024, 4, quantity=1, project="West Spain Apts", address="655 W SPAIN ST UNIT 4")]
        cells, identity_, p6, p7 = resolve_gran(rows)
        self.assertEqual(p7.groups, ())
        self.assertEqual([a for a in p7.cell_dispositions.values() if a.rule == "granularity_subset"], [])
        # control: one project row with its unit rows is still rule 10
        rows[1]["NO_ENTITLEMENTS"] = rows[1]["VLOW_INCOME_DR"] = "1"
        rows[2]["NO_ENTITLEMENTS"] = rows[2]["VLOW_INCOME_DR"] = "1"
        self.assertTrue(resolve_gran(rows)[3].groups)


class Round8Tests(unittest.TestCase):
    """Engine round 8 (Revision 111)."""
    rel = staticmethod(identity.address_relation)

    def test_convention_16_canyon_is_a_suffix_word(self):
        """Rancho / Topanga: `3101 Old Topanga Canyon` against `3101 Old Topanga Canyon Rd`."""
        self.assertEqual(self.rel("3101 Old Topanga Canyon", "3101 Old Topanga Canyon Rd"), "pre")  # one street minus a trailing suffix word (Revision 120)
        self.assertEqual(self.rel("3101 Old Topanga Canyon Dr", "3101 Old Topanga Canyon Rd"), "ne")
        parsed = identity._parse_address("3101 Old Topanga Canyon")
        self.assertEqual((parsed.name, parsed.suffix), (("OLD", "TOPANGA"), "CYN"))
        parsed = identity._parse_address("3101 Old Topanga Canyon Rd")
        self.assertEqual((parsed.name, parsed.suffix), (("OLD", "TOPANGA", "CANYON"), "RD"))
        self.assertEqual(self.rel("1038 Regal Canyon Dr", "1038 Regal Canyon Drive"), "eq")
        self.assertEqual(self.rel("3101 Old Topanga Canyon", "3101 Old Topanga Cyn"), "eq")

    def test_convention_19_parentheses_do_not_hide_an_id_like_word(self):
        keys = identity.permit_key("HIST-184097  (B22-0529)")
        self.assertEqual(len(keys), 2)
        self.assertEqual(identity.permit_relation(keys, identity.permit_key("B22-0529")), "equal")

    def test_c6_11_a_merge_survives_the_triangle_ownership_of_a_third_record(self):
        """Glendale 938 E Dryden St: `BCB2106308` and `PADU2106174` are one unit (a), although a third record that is
        SAME with the building record and two projects with the planning record owns the building record."""
        a = source(2021, "938 E DRYDEN ST", ent="2021-08-20", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="BCB2106308", UNIT_CAT="ADU")
        b = source(2021, "938 E DRYDEN ST", ent="2021-08-20", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="PADU2106174", UNIT_CAT="ADU")
        c = source(2022, "938 E DRYDEN ST", ent="2022-03-01", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="BCB2106308", UNIT_CAT="ADU")
        log = run([a, b, c]).verification
        self.assertIn((2, "entitlement", "duplicate_entry"),
                      {(r["src"], r["stage"], r["rule"]) for r in log if r["action"] == "stage_blanked"})

    def test_c6_11_b_a_blank_project_name_is_not_a_different_scope(self):
        a = {**record("3038 WINDRIFT CT", permit="2021-4429"), "JURIS_NAME": "THOUSAND OAKS", "PROJECT_NAME": ""}
        b = {**record("3038 WINDRIFT CT", permit="2021-70411 ADUD"), "JURIS_NAME": "THOUSAND OAKS",
             "PROJECT_NAME": "CAVANAGH-512 SF DETACHED ADU AND 405.75"}
        self.assertFalse(identity._scopes_differ(a, b))

    def test_convention_21_a_list_reads_as_its_first_address_everywhere(self):
        listed = "6300 N RANDI AVE BLDG F-1-77; 22121 W ERWIN ST BLDG F-1-78"
        self.assertEqual(self.rel(listed, "6300 N RANDI AVE BLDG F-1-77"), "eq")
        self.assertEqual(self.rel(listed, "6300 N RANDI AVE BLDG F-1-77; 22121 W ERWIN ST BLDG F-1-78"), "eq")
        parsed = identity._parse_address(listed)
        self.assertEqual((parsed.numbers, parsed.designators), (frozenset({"6300"}), ("F-1-77",)))


class Round9Tests(unittest.TestCase):
    """Conventions 22 and 23, and the duplicate-blanking safety (Revision 112)."""

    def test_convention_22_a_trailing_number_on_a_mobile_home_record_is_the_space(self):
        def rec(address, category="MH"):
            return {**record(address), "JURIS_NAME": "SAN DIEGO COUNTY", "UNIT_CAT": category, "YEAR": "2021"}
        ctx = identity.Context()
        relate = lambda a, b: identity.relate(a, b, ctx).components["address"]
        self.assertEqual(relate(rec("13162 I-8 BUSINESS 78"), rec("13162 I-8 BUSINESS 20")), "unit_ne")
        self.assertEqual(relate(rec("13162 I-8 BUSINESS 78"), rec("13162 I-8 BUSINESS #78")), "eq")
        self.assertEqual(relate(rec("13162 I-8 BUSINESS 78"), rec("13162 I-8 BUSINESS")), "umiss")
        # not for other categories
        self.assertEqual(relate(rec("13162 I-8 BUSINESS 78", "SFD"), rec("13162 I-8 BUSINESS 20", "SFD")), "ne")
        # four digits are not a space number
        self.assertNotEqual(relate(rec("13162 I-8 BUSINESS 1234"), rec("13162 I-8 BUSINESS")), "umiss")

    def test_convention_23_an_address_held_in_project_name(self):
        def rec(name):
            return {**record("A-TOWN: AREA G", permit="DEV2018-00027"), "JURIS_NAME": "ANAHEIM", "PROJECT_NAME": name,
                    "APN": "23212135"}
        ctx = identity.Context()
        a, b = rec("1879 S UNION ST, ANAHEIM, CA 92805"), rec("1859 S UNION ST 29,30,31,32,33 *")
        relation = identity.relate(a, b, ctx)
        self.assertEqual(relation.components["address"], "ne")
        self.assertEqual(relation.verdict, "UNRELATED")
        # control: a name without a house number and street leaves the address missing
        c = identity.relate(rec("A-TOWN AREA G"), rec("A-TOWN AREA H"), ctx)
        self.assertEqual(c.components["address"], "m")
        # a present address wins over the name
        d = {**a, "STREET_ADDRESS": "5 ELM ST"}
        self.assertEqual(identity.relate(d, {**b, "STREET_ADDRESS": "5 ELM ST"}, ctx).components["address"], "eq")

    def test_the_duplicate_blanking_needs_the_earlier_copy_to_be_counted(self):
        """A and B are one house entered twice in the 2022 filing (2021-08-20). A conflicts with an in-year owner D and
        is blanked, so B is not blanked as its duplicate: one copy stays counted."""
        a = source(2022, "938 E DRYDEN ST", ent="2021-08-20", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="BCB2106308", UNIT_CAT="ADU")
        b = source(2022, "938 E DRYDEN ST", ent="2021-08-20", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="PADU2106174", UNIT_CAT="ADU")
        d = source(2021, "938 E DRYDEN ST", ent="2021-09-09", JURIS_NAME="GLENDALE", JURS_TRACKING_ID="BCB2106308", UNIT_CAT="ADU")
        log = run([a, b, d]).verification
        outcome = {r["src"]: (r["action"], r["rule"]) for r in log if r["stage"] == "entitlement"}
        self.assertEqual(outcome[1], ("stage_blanked", "conflict_with_in_year_owner"))
        self.assertEqual(outcome[2][0], "stage_relocated")  # one counted copy of the 2022 entry
        # control: when the earlier copy is counted, the later one is still blanked
        log = run([a, b]).verification
        self.assertIn((2, "entitlement", "duplicate_entry"),
                      {(r["src"], r["stage"], r["rule"]) for r in log if r["action"] == "stage_blanked"})


class Round9bTests(unittest.TestCase):
    """Conventions 22 and 23 are read by every rule that reads an address."""

    def atown(self, **kw):
        return {**record("A-TOWN: AREA G", permit="DEV2018-00027"), "JURIS_NAME": "ANAHEIM",
                "PROJECT_NAME": "1879 S UNION ST, ANAHEIM, CA 92805", "APN": "23212135", **kw}

    def test_entry_tokens_see_the_address_held_in_project_name(self):
        row = self.atown(JURS_TRACKING_ID="1879 BLD")  # an id that starts with the record's (project-name) house number
        self.assertEqual(identity._entry_tokens(row, identity.Context()), [])
        control = self.atown(JURS_TRACKING_ID="BLD2018-00027")
        self.assertEqual([t for t, _ in identity._entry_tokens(control, identity.Context())], ["BLD2018-00027"])

    def test_the_unlabeled_test_sees_the_address_held_in_project_name(self):
        """Identical A-TOWN rows whose only id is a project number: the address in PROJECT_NAME has a house number, so
        the rows are labeled and the copy merges (before: flagged `unlabeled_identical_row`, both counted)."""
        def row(**kw):
            return source(2021, "A-TOWN: AREA G", ent="2019-05-29", permit="", JURIS_NAME="ANAHEIM",
                          JURS_TRACKING_ID="DEV2018-00027", PROJECT_NAME="1879 S UNION ST, ANAHEIM, CA 92805",
                          APN="23212135", **kw)
        others = [source(2021, f"{n} ELM ST", ent="2019-06-29", JURIS_NAME="ANAHEIM", JURS_TRACKING_ID="DEV2018-00027",
                         PROJECT_NAME=f"Elm {n}") for n in (1, 2)]  # the id sits on two addresses: a project number
        log = run([row(), row(), *others]).verification
        self.assertEqual({r["src"] for r in log if r["rule"] == "unlabeled_identical_row"}, set())
        self.assertEqual({r["src"] for r in log if r["action"] == "row_deduplicated"}, {2})
        # control: with no address anywhere the identical rows stay unlabeled
        bare = lambda: {**row(), "PROJECT_NAME": "A-TOWN AREA G"}
        log = run([bare(), bare(), *others]).verification
        self.assertEqual({r["src"] for r in log if r["rule"] == "unlabeled_identical_row"}, {1, 2})

    def test_the_mobile_home_space_reaches_the_unit_letter_census_and_the_blocks(self):
        def rec(address, apn):
            return {**record(address), "JURIS_NAME": "SAN DIEGO COUNTY", "UNIT_CAT": "MH", "APN": apn, "YEAR": "2021"}
        frame = pd.DataFrame([rec("13162 I-8 BUSINESS 78", "1"), rec("13162 I-8 BUSINESS 20", "1")])
        relations = identity.build_row_identity(frame).relations
        self.assertEqual({k: v.components["address"] for k, v in relations.items()}, {(1, 2): "unit_ne"})


class Round9cTests(unittest.TestCase):
    def test_convention_20_applies_to_r7_street_keys(self):
        """`E` and `N` after the suffix are unit letters on a street whose records carry unit letters; the rule 10 parcel and
        street key then ignores them (before: two different directionals, no link)."""
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        project = filing_row(2021, 100, quantity=10, apn="8550021055", address="12770 Torch St E")
        unit = filing_row(2022, 200, quantity=1, apn="8550021055", address="12770 Torch St N")
        census = filing_row(2020, 300, quantity=1, apn="8550021056", address="12770 Torch St D", date="2020-01-01")
        self.assertTrue(resolve_gran([project, unit, census])[3].groups)
        # control: without a unit-letter neighbour the two letters are different directionals
        self.assertFalse(resolve_gran([project, unit])[3].groups)

    def test_numbered_avenue_reads_its_name_and_directional(self):
        rel = identity.address_relation
        parsed = identity._parse_address("315 1/2-1/4 S AVENUE 20")
        self.assertEqual((parsed.name, parsed.direction, parsed.suffix), (("AVE", "20"), "S", ""))
        self.assertEqual(parsed.numbers, frozenset({"315 1/2", "315 1/4"}))
        self.assertEqual(identity._parse_address("233-233 1/2 E AVENUE 38").numbers, frozenset({"233", "233 1/2"}))
        self.assertEqual(rel("315 S AVENUE 20", "315 AVENUE 20"), "pre")
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        project = filing_row(2018, 100, quantity=2, apn="5447031008", address="315 AVENUE 20")
        unit = filing_row(2020, 200, quantity=1, apn="5447031008", address="315 1/2-1/4 S AVENUE 20")
        cells, _, p6, p7 = resolve_gran([project, unit])
        self.assertTrue(p7.groups)
        self.assertEqual(p7.cell_dispositions[2, "entitlement"].rule, "granularity_subset")


class Round10Tests(unittest.TestCase):
    """Engine round 10 (rule 9, rule 13, convention 18; Revision 114)."""

    def chino(self, **kw):
        row = lambda address, **f: source(2025, address, ent="2022-10-17", permit="2024-09-18", JURIS_NAME="CHINO",
                                          JURS_TRACKING_ID="20312", PROJECT_NAME="B24-1659", **f)
        others = [source(2025, f"{n} LINDEN LN", ent="2022-11-01", JURIS_NAME="CHINO", JURS_TRACKING_ID="20312",
                         PROJECT_NAME=f"B24-{n}") for n in (16101, 16103)]  # the id sits on other addresses: a project number
        return [row("16117 LINDEN LN", **kw), row("16117 LINDEN LN", **kw), *others]

    def test_c6_21_same_filing_copies_with_an_off_year_value_count_once(self):
        """Chino 16117 Linden Ln (797364/758827): two SAME records of one filing, entitlement 2022-10-17."""
        rows = self.chino()
        rows[0], rows[1] = {**rows[0], "NOTES": "a"}, {**rows[1], "NOTES": "b"}  # not identical, not a blank-field copy
        log = run(rows).verification
        entitlement = {r["src"]: (r["action"], r["rule"], r["destination_year"]) for r in log
                       if r["stage"] == "entitlement" and r["src"] in (1, 2)}
        self.assertEqual(entitlement[1][:2], ("stage_relocated", "stale_carrier"))
        self.assertEqual(entitlement[2][:2], ("stage_blanked", "stale_carrier"))

    def test_c6_21_exclusions_row_per_row_and_separate_entries_count_both(self):
        rows = self.chino()
        rows[0], rows[1] = {**rows[0], "NOTES": "a"}, {**rows[1], "NOTES": "b", "NO_ENTITLEMENTS": "2", "VLOW_INCOME_DR": "2"}  # counts differ: rule 7
        log = run(rows).verification
        self.assertEqual({r["src"] for r in log if r["stage"] == "entitlement" and r["rule"] == "stale_carrier" and r["src"] in (1, 2)}, set())

    def test_convention_18_a_single_letter_comma_segment_is_a_unit(self):
        rel = identity.address_relation
        self.assertEqual(rel("1021 W NORTH ST, B", "1021 W NORTH ST B (Second Unit)"), "eq")
        self.assertEqual(rel("1021 W NORTH ST, B, ANAHEIM, CA 92805", "1021 W NORTH ST B (Second Unit)"), "eq")
        self.assertEqual(rel("1021 W NORTH ST, B", "1021 W NORTH ST, C"), "unit_ne")


class Round10bTests(unittest.TestCase):
    def test_convention_1_a_digit_bearing_intersection_is_an_address(self):
        """Carmel `SEC Lincoln Street & 3rd Avenue`: a crossing with a numbered street is still a crossing."""
        rel = identity.address_relation
        self.assertEqual(rel("SEC Lincoln Street & 3rd Avenue", "Lincoln Street & 3rd Avenue"), "eq")
        self.assertEqual(rel("SEC Lincoln Street & 3rd Avenue", "3rd Ave & Lincoln St"), "eq")
        self.assertEqual(rel("SEC Lincoln Street & 3rd Avenue", "SEC Lincoln Street & 4th Avenue"), "ne")
        # one suffix word only (P1 ruling: the one-suffix rows stay missing)
        self.assertEqual(rel("SEC Lincoln & 3rd Ave", "SEC Lincoln Street & 3rd Avenue"), "m")
        # a house-numbered address is untouched
        self.assertEqual(rel("12 & 14 MAIN ST", "12&14 MAIN ST"), "eq")


class Round10cTests(unittest.TestCase):
    def test_numbered_avenue_suffix_word_first_is_canonical(self):
        """Lancaster `3831 West Avenue K-10` vs `3831 W Ave K-10`: the leading suffix word reads in its standard form."""
        rel = identity.address_relation
        self.assertEqual(rel("3831 West Avenue K-10", "3831 W Ave K-10"), "eq")
        self.assertEqual(rel("5652 W AVENUE L1", "5652 W Ave L1"), "eq")
        self.assertEqual(rel("315 AVENUE 20", "315 AVE 20"), "eq")
        self.assertEqual(rel("3831 W Avenue K-10", "3831 W Avenue K-11"), "ne")

    def test_c6_11_b_a_ten_digit_id_is_a_permit_not_a_parcel(self):
        """Bakersfield 5121 Pomerado Way: tracking id `1800002036` twice in one filing, parcels differ, SFD."""
        base = {**record("5121 POMERADO WAY", permit="1800002036"), "JURIS_NAME": "BAKERSFIELD", "YEAR": "2018",
                "UNIT_CAT": "SFD", "APN": "58330301001", "ENT_APPROVE_DT1": "", "NO_ENTITLEMENTS": "0",
                "BP_ISSUE_DT1": "2018-03-16", "NO_BUILDING_PERMITS": "1", "CO_ISSUE_DT1": "", "NO_OTHER_FORMS_OF_READINESS": ""}
        other = {**base, "APN": "129001"}
        relation = identity.relate(base, other, identity.build_context([base, other]))
        self.assertEqual((relation.verdict, relation.entry_rule), ("NEAR", "same_permit_twice"))
        for token in ("6313-022-001", "6313-0221-0001"):  # groups of 3 to 4 digits are parcel-shaped
            self.assertEqual(identity._entry_tokens({**base, "JURS_TRACKING_ID": token}, identity.Context()), [])

    def test_c6_22_no_unit_holds_two_projects_after_ownership(self):
        """A chain: A (permit P1) and C (permit P2) are two projects; the permit-less B and D are SAME with both."""
        def row(year, tracking, ent):
            return source(year, "12 MAIN ST", ent=ent, JURIS_NAME="CLOVIS", JURS_TRACKING_ID=tracking, UNIT_CAT="5+")
        rows = [row(2019, "CMBM-000378-2017", "2019-05-01"), row(2020, "", "2019-05-01"),
                row(2021, "CMBM-000380-2017", "2019-05-01"), row(2022, "", "2019-05-01")]
        frame = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        cells = engine.build_cells(frame)
        evidence = engine.build_row_identity(frame)
        live = cells
        dropped = engine._triangle_dropped_links(evidence.relations, live, evidence)
        parent = {i: i for i in range(1, 5)}
        def find(x):
            while parent[x] != x:
                x = parent[x]
            return x
        for (a, b), relation in evidence.relations.items():
            if (a, b) not in dropped and (relation.verdict == "SAME" or relation.verdict == "NEAR" and not relation.evidence):
                parent[find(a)] = find(b)
        self.assertNotEqual(find(1), find(3))  # the two permits never share a unit
        two = [(a, b) for (a, b), r in evidence.relations.items() if r.verdict == "TWO_UNITS"]
        self.assertEqual(two, [(1, 3)])


class J3PrefixTests(unittest.TestCase):
    """rule 3 narrowed (Revision 116): a letters-only prefix difference is formatting only when compatible."""
    relation = staticmethod(lambda a, b: identity.permit_relation(identity.permit_key(a), identity.permit_key(b)))

    def test_compatible_prefixes_are_one_permit(self):
        for a, b in (("BFT20-0156", "BF20-0156"), ("SRP-01774-2020", "SPR-01774-2020"), ("BLDG-24386", "24386"),
                     ("BCB1718826", "BB1718826"), ("BP-2024-00110", "bp2024 110"), ("BLDGR-2023-01688", "BLDG-2023-01688")):
            with self.subTest(a=a, b=b):
                self.assertEqual(self.relation(a, b), "equal")

    def test_entirely_different_prefixes_are_different_series(self):
        for a, b in (("RPPL2020000839", "PRJ2020-000839"), ("PHCR2018-00082", "CBNR2018-00082")):
            with self.subTest(a=a, b=b):
                self.assertEqual(self.relation(a, b), "differs")
        self.assertTrue(identity._prefix_compatible("", "RPPL"))
        self.assertFalse(identity._prefix_compatible("RPPL", "PRJ"))

    def test_the_census_does_not_join_different_series(self):
        def rec(address, tracking):
            return {**record(address), "JURS_TRACKING_ID": tracking}
        frame = [rec("9230 BUCKEYE WAY", "PHCR2018-00082"), rec("6918 DRY CREEK RD", "CBNR2018-00082")]
        self.assertEqual(identity.build_context(frame).project_numbers, {})
        compatible = [rec("9230 BUCKEYE WAY", "BFT20-0156"), rec("6918 DRY CREEK RD", "BF20-0156")]
        # rule 3 (S4 task 3): across two addresses `BFT` and `BF` are different series, so not one project number
        self.assertFalse(identity.build_context(compatible).project_numbers)
        same = [rec("9230 BUCKEYE WAY", "BFT20-0156"), rec("6918 DRY CREEK RD", "BFT20-0156")]
        self.assertTrue(identity.build_context(same).project_numbers)  # control: one id on two addresses

    def test_la_county_pair_reads_permit_differs(self):
        """210006 (`RPPL2020009144`) vs 296295 (`RPPL2020000839`, also `PRJ2020-000839` on three Littlerock records)."""
        def rec(address, tracking, name):
            return {**record(address), "JURIS_NAME": "LOS ANGELES COUNTY", "JURS_TRACKING_ID": tracking, "PROJECT_NAME": name,
                    "YEAR": "2020", "APN": "5847015006"}
        a = rec("1221 E New York Drive", "RPPL2020009144", "PRJ2020-002982")
        b = rec("1221 E New York Drive", "RPPL2020000839", "2020-000258")
        littlerock = [rec("VAC/FT TEJON/VIC 82ND ST E, Littlerock CA 93543", "RPPL2020002992", "PRJ2020-000839") for _ in range(3)]
        ctx = identity.build_context([a, b, *littlerock])
        self.assertEqual(identity.relate(a, b, ctx).components["permit"], "differs")

    def test_r7_project_links_need_compatible_prefixes(self):
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        def rows(prefix_unit):
            return [filing_row(2021, 1, quantity=10, address="1 A ST", permit="PHCR2018-00082", apn="1"),
                    filing_row(2021, 2, quantity=1, address="2 B ST", permit="PHCR2018-00082", apn="2"),
                    filing_row(2022, 3, quantity=1, address="3 C ST", permit=f"{prefix_unit}2018-00082", apn="3"),
                    filing_row(2022, 4, quantity=1, address="4 D ST", permit=f"{prefix_unit}2018-00082", apn="4")]
        self.assertFalse(resolve_gran(rows("CBNR"))[3].groups)
        self.assertTrue(resolve_gran(rows("PHCP"))[3].groups)  # one letter apart: one series


class Round12Tests(unittest.TestCase):
    def test_apn_comparison_tolerates_a_0000_suffix(self):
        """Big Bear Lake `030610113` = `306101130000`."""
        relation = identity.parcel_relation
        self.assertEqual(relation("030610113", "", "306101130000", ""), "equal")
        self.assertEqual(relation("030610113", "", "306101130000", ""), relation("306101130000", "", "030610113", ""))
        self.assertEqual(relation("07129318", "", "7129318000", ""), "equal")  # the `000` tolerance stays
        self.assertEqual(relation("030610113", "", "306101140000", ""), "differs")

    def test_montclair_unit_row_inside_its_project_row_is_blanked(self):
        """Montclair `5479 Palo Verde` (1 unit, parcel `1008-601-70-0000`, case 2020-28) inside the `5477 Palo Verde`
        3-unit project row (same case, same stage date); a second project (case 2020-27) shares only the name `SFR`."""
        gran = run_path(str(Path(__file__).parent / "test_granularity.py"))
        filing_row, resolve_gran = gran["filing_row"], gran["resolve"]
        def row(year, address, quantity, apn, case, name):
            return filing_row(year, 0, quantity=quantity, project=name, address=address, permit=f"Case No. {case}", apn=apn)
        rows = [row(2021, "5479 Palo Verde", 1, "1008-601-70-0000", "2020-28", "SFR"),
                row(2021, "5479 Palo Verde", 1, "1008-601-69-0000", "2020-27", "SFR"),
                row(2020, "5477 Palo Verde", 3, "1008-601-70", "2020-28", "N/A"),
                row(2020, "5479 Palo Verde", 3, "1008-601-69", "2020-27", "N/A"),
                # case 2020-28 on two addresses in one filing (2021) makes it a project number (rule 3)
                row(2021, "5477 Palo Verde", 1, "1008-601-70", "2020-28", "Lot 7")]
        _, _, p6, p7 = resolve_gran(rows)
        self.assertEqual(p7.cell_dispositions[1, "entitlement"].rule, "granularity_subset")
        self.assertEqual(p7.cell_dispositions[2, "entitlement"].rule, "granularity_subset")

    def test_c6_22_the_guard_refuses_a_link_between_two_project_groups(self):
        """Chain: A (permit P1) and C (permit P2) are two projects; the permit-less B joins A first (earliest filing),
        so the later link B-C is refused and C stays out of A's unit."""
        def row(year, tracking):
            return source(year, "12 MAIN ST", ent="2019-05-01", JURIS_NAME="CLOVIS", JURS_TRACKING_ID=tracking, UNIT_CAT="5+")
        frame = pd.DataFrame([row(2019, "CMBM-000378-2017"), row(2020, ""), row(2021, "CMBM-000380-2017")],
                             columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        cells = engine.build_cells(frame)
        evidence = engine.build_row_identity(frame)
        dropped = engine._triangle_dropped_links(evidence.relations, cells, evidence)
        self.assertIn((2, 3), dropped)
        self.assertNotIn((1, 2), dropped)


class Round12bTests(unittest.TestCase):
    def test_palm_springs_inner_code_between_numeric_runs_is_kept_in_both_spellings(self):
        """`5.1449 PD-389` and `5.1449-PD389`: the `PD` between the two numbers is part of the number either way."""
        key = identity.permit_key
        self.assertEqual(identity.permit_relation(key("5.1449 PD-389"), key("5.1449-PD389")), "equal")
        self.assertEqual(identity.permit_relation(key("5.1449 PD-389"), key("5.1449 PD-390")), "differs")
        # trailing and leading words still drop
        self.assertEqual(identity.permit_relation(key("22-011 ADU"), key("22-011")), "equal")
        self.assertEqual(identity.permit_relation(key("1041 Hacienda Dr"), key("1041 Hacienda")), "equal")


class Round12cTests(unittest.TestCase):
    def test_c6_22_the_guard_relates_uncompared_pairs_on_demand(self):
        """Records 1 and 4 are UNRELATED (different addresses, never compared) and are joined only through 2 and 3, which are
        SAME with each other and with them (no pair of partners is a stored two-project pair): the guard cuts the chain."""
        from types import SimpleNamespace
        same = lambda: identity.Relation("SAME", (), {"permit": "missing", "parcel": "equal", "address": "eq"}, frozenset())
        relations = {(1, 2): same(), (1, 3): same(), (2, 3): same(), (2, 4): same(), (3, 4): same()}
        records = {1: {**record("12 MAIN ST"), "YEAR": "2019"}, 2: {**record("12 MAIN ST"), "YEAR": "2020"},
                   3: {**record("99 OAK AVE"), "YEAR": "2021"}, 4: {**record("99 OAK AVE"), "YEAR": "2022"}}
        ctx = identity.Context()
        evidence = SimpleNamespace(record_of=lambda src: records[src], context=ctx)
        self.assertEqual(identity.relate(records[1], records[4], ctx).verdict, "UNRELATED")
        live = pd.DataFrame([{"src": s, "stage": "entitlement", "date": "2019-05-01", "count": 1,
                              "filing_year": int(records[s]["YEAR"])} for s in records])
        dropped = engine._triangle_dropped_links(relations, live, evidence)
        parent = {i: i for i in records}
        def find(x):
            while parent[x] != x:
                x = parent[x]
            return x
        for (a, b) in relations:
            if (a, b) not in dropped:
                parent[find(a)] = find(b)
        self.assertNotEqual(find(1), find(4))


class Round13Tests(unittest.TestCase):
    """Engine round 13: address shapes (conventions 5, 13, 16, fix task 3) aligned with the reference."""
    rel = staticmethod(identity.address_relation)

    def test_convention_13_the_same_directionals_before_or_after_compare_equal(self):
        self.assertEqual(self.rel("408 N EAST RUSTIC ROAD", "408 EAST RUSTIC ROAD N"), "eq")
        self.assertEqual(self.rel("408 N EAST RUSTIC ROAD", "408 EAST RUSTIC ROAD S"), "ne")
        self.assertEqual(self.rel("408 N EAST RUSTIC ROAD", "408 EAST RUSTIC ROAD"), "ne")
        self.assertEqual(identity._parse_address("408 N EAST RUSTIC ROAD").name, ("RUSTIC",))
        self.assertEqual(self.rel("1021 W NORTH ST", "1021 NORTH ST"), "pre")  # round 7 stays

    def test_convention_16_refined_a_trailing_suffix_word_is_a_missing_suffix(self):
        self.assertEqual(self.rel("3101 Old Topanga Canyon", "3101 Old Topanga Canyon Rd"), "pre")
        self.assertEqual(self.rel("620 SILVER SPUR", "620 SILVER SPUR WAY"), "pre")
        self.assertEqual(self.rel("620 SILVER SPUR UNIT A", "620 SILVER SPUR WAY UNIT A"), "pre")
        self.assertEqual(self.rel("3101 Old Topanga Canyon Dr", "3101 Old Topanga Canyon Rd"), "ne")  # different final suffix words
        # convention 16 (2026-11-30): no fuzzy matching, except the one explicit misspelling `CICLE` = `CIRCLE`
        self.assertEqual(self.rel("1348 RIVER RUN CICLE", "1348 RIVER RUN CIRCLE"), "eq")

    def test_item_5_hash_equals_any_designator_kind_and_kinds_otherwise_differ(self):
        self.assertEqual(self.rel("1231 Pine Rock Drive BLDG D", "1231 Pine Rock Dr. #D"), "eq")
        self.assertEqual(self.rel("8712 TAMARACK WAY UNIT #B", "8712 TAMARACK WAY #B"), "eq")
        self.assertEqual(self.rel("8712 TAMARACK WAY UNIT# B", "8712 TAMARACK WAY # B"), "eq")
        self.assertEqual(self.rel("1231 PINE ROCK DR BLDG D", "1231 PINE ROCK DR UNIT D"), "unit_ne")
        self.assertEqual(self.rel("1231 PINE ROCK DR BLDG D", "1231 PINE ROCK DR #E"), "unit_ne")

    def test_fix_task_3_any_leading_punctuation_before_the_house_number_is_stripped(self):
        for lead in ("- 109", "-109", "(-109", "* 109", "; 109", "\u2022 109", "#109"):
            self.assertEqual(self.rel(lead + " Silang St", "109 Silang St"), "eq", lead)

    def test_a_street_named_by_a_direction_without_a_suffix(self):
        self.assertEqual(self.rel("2 North Rd", "2 North"), "pre")
        self.assertEqual(self.rel("2 North Rd", "2 NORTH ROAD"), "eq")
        self.assertEqual(self.rel("2 North Rd", "2 South Rd"), "ne")


class Round13cTests(unittest.TestCase):
    def test_c6_11_a_cell_merge_stops_at_a_stage_that_holds_different_dates(self):
        """Los Altos 355 Los Altos Ave: `BLD23-01068` and `SB922-0011` share the permit event 2023-08-22, but the
        entitlement dates differ (2023-08-22 and 2023-06-07): rule 7 decide, the cells stay counted."""
        a = source(2023, "355 LOS ALTOS AVE", ent="2023-08-22", permit="2023-08-22", JURIS_NAME="LOS ALTOS",
                   JURS_TRACKING_ID="BLD23-01068", UNIT_CAT="ADU", APN="16732016")
        b = source(2023, "355 LOS ALTOS AVE", ent="2023-06-07", permit="2023-08-22", JURIS_NAME="LOS ALTOS",
                   JURS_TRACKING_ID="SB922-0011", UNIT_CAT="ADU", APN="16732016")
        log = run([a, b]).verification
        self.assertEqual([r for r in log if r["rule"] == "duplicate_entry"], [])
        # control: with equal entitlement dates the planning-against-building pair still merges its shared event
        b2 = {**b, "ENT_APPROVE_DT1": "2023-08-22"}
        log = run([a, b2]).verification
        self.assertTrue([r for r in log if r["rule"] == "duplicate_entry"])


class Round14Tests(unittest.TestCase):
    def test_wy_is_way(self):
        rel = identity.address_relation
        self.assertEqual(rel("1 SKIPPER COVE WY", "1 SKIPPER COVE WAY"), "eq")
        self.assertEqual(identity._parse_address("1 SKIPPER COVE WY").suffix, "WAY")

    def test_convention_15_a_parenthesized_count_is_not_a_designator(self):
        rel = identity.address_relation
        self.assertEqual(rel("12 RAILWAY AVE (2 UNITS)", "12 RAILWAY AVE"), "eq")
        self.assertEqual(rel("12 RAILWAY AVE (2 UNITS)", "12 RAILWAY AVE (3 UNITS)"), "eq")
        self.assertEqual(rel("12 RAILWAY AVE (UNIT 2)", "12 RAILWAY AVE (UNIT 3)"), "unit_ne")

    def test_count_flags_follow_the_one_date_merges(self):
        """Chino 16379 East Preserve Lp: a same-filing SAME pair whose dates agree and counts differ is flagged only when
        neither record is merged away by rule 7 (the record with a count 4 on 2019-12-11 is the one-date copy of the 2019-02-26 one)."""
        def row(date, count):
            return source(2019, "16379 EAST PRESERVE LP", completion=date, JURIS_NAME="CHINO", JURS_TRACKING_ID="19994",
                          UNIT_CAT="2 to 4", **{"NO_OTHER_FORMS_OF_READINESS": str(count), "CO_VLOW_INCOME_DR": str(count)})
        rows = [row("2019-02-26", 4), row("2019-12-11", 2), row("2019-12-11", 4)]
        log = run(rows).verification
        removed = {r["src"] for r in log if r["action"] == "row_deduplicated"}
        flagged = {r["src"] for r in log if r["rule"] == "same_filing_count_differs"}
        self.assertEqual(removed, {3})
        self.assertEqual(flagged, set())


class Round14bTests(unittest.TestCase):
    def test_c6_11_a_stops_at_a_stage_that_holds_different_dates(self):
        """Ross 10 Lagunitas: `B2408-06` (building) and `ADU24-0006` (ADU is a Ross planning key) share the entitlement
        event, but the permit dates differ (2024-11-01 and 2024-11-04): the pair stays two units."""
        def rec(tracking, permit):
            return {**record("10 LAGUNITAS", permit=tracking), "JURIS_NAME": "ROSS", "YEAR": "2024", "UNIT_CAT": "ADU",
                    "BP_ISSUE_DT1": permit, "NO_BUILDING_PERMITS": "1"}
        a, b = rec("B2408-06", "2024-11-01"), rec("ADU24-0006", "2024-11-04")
        self.assertEqual(identity.relate(a, b, identity.build_context([a, b])).verdict, "TWO_UNITS")
        c = rec("ADU24-0006", "2024-11-01")  # control: equal permit dates merge as planning against building
        self.assertEqual(identity.relate(a, c, identity.build_context([a, c])).entry_rule, "planning_vs_building")


class Round15Tests(unittest.TestCase):
    """P6 rules 2, 3, 5, 7 and 8: a record's same unit is its SAME cluster plus its direct NEAR neighbours."""

    def test_a_hyphen_before_a_designator_word_is_punctuation(self):
        rel = identity.address_relation
        self.assertEqual(rel("259 - 261 RAILWAY AVE (2 UNITS) BUILDING 7", "259 - 261 RAILWAY AVE -BUILDING 7"), "eq")

    def test_longfellow_near_neighbours_that_are_not_linked_to_each_other_still_blank_the_copy(self):
        """Campbell `1134 LONGFELLOW AVE` 726006: NEAR to many records that are not NEAR to each other, all off-year with the
        same permit event. The earliest filing's copy relocates and the rest blank as `near_unit_copy`."""
        def row(year, tenure):
            return source(year, "1134 LONGFELLOW AVE", permit="2020-07-12", JURIS_NAME="CAMPBELL", JURS_TRACKING_ID="BLD-2020-726",
                          APN="42404038", UNIT_CAT="ADU", TENURE=tenure)
        # each later filing differs from the first in tenure (NEAR) but the filings differ from each other in a second way
        rows = [row(2020, "Owner")]
        for year, tenure in ((2021, "Renter"), (2022, "Renter")):
            rows.append(row(year, tenure))
        log = run(rows).verification
        outcome = {r["src"]: (r["action"], r["rule"]) for r in log if r["stage"] == "permit"}
        self.assertEqual(outcome[2][0], "stage_blanked")
        self.assertEqual(outcome[3][0], "stage_blanked")
        self.assertNotIn(1, {s for s, (a, _) in outcome.items() if a == "stage_blanked"})

    def test_a_duplicate_entry_cell_keeps_the_flags_the_rules_gave_it(self):
        """Stanislaus 610072: the later copy of one house entered twice is blanked `duplicate_entry` and keeps
        the flag its rule gave it (rule 13): rule 9's `s2_1_high_likelihood`, since the unit's 2025 filing holds the same
        permit in-year with a 2025 date, which rule 9 counts once at the earlier date (S4 task 2)."""
        import pandas
        def row(year, permit, rent):
            return source(year, "1351 HAYS ST", permit=permit, JURS_TRACKING_ID="BLD2023-2415", UNIT_CAT="ADU",
                          TENURE="Renter", NO_FA_DR=rent)
        frame = pandas.DataFrame([row(2024, "2024-03-19", "1 BR"), row(2024, "2024-03-19", "2 BR"),
                                  row(2025, "2025-03-24", "1 BR")])
        cells = engine.build_cells(frame)
        evidence = engine.build_row_identity(frame)
        actions = engine.resolve_cells(cells, evidence, engine.resolve_rows(frame, cells, evidence))
        duplicates = [d for (src, stage), d in actions.items() if stage == "permit" and d.rule == "duplicate_entry"]
        self.assertEqual(len(duplicates), 1)
        self.assertIn("s2_1_high_likelihood", duplicates[0].flags)
        self.assertEqual(actions[3, "permit"].rule, "s2_1_once")


class Round16Tests(unittest.TestCase):
    """Revision 124: conventions 18, 22 and 24, the missing-suffix block, item 4(B), id-like words, count flags."""

    def test_convention_24_a_hyphen_after_the_house_number_is_punctuation(self):
        rel = identity.address_relation
        self.assertEqual(rel("822 - OVERSTONE AVE", "822 Overstone Avenue, Madera"), "eq")
        self.assertEqual(rel("3130- FAIRMEDE DR UNIT 2", "3130 FAIRMEDE DR UNIT 2"), "eq")
        self.assertEqual(rel("12-16 MAIN ST", "12 MAIN ST"), "ne")  # a hyphen joining two numbers stays a range

    def test_convention_18_a_letter_after_the_suffix_before_a_locality_tail_is_a_designator(self):
        rel = identity.address_relation
        self.assertEqual(rel("490 55TH ST A LONG BEACH CA 90805", "490 55TH ST A, Long Beach, CA 90805"), "eq")
        self.assertEqual(rel("490 55TH ST A LONG BEACH CA 90805", "490 55TH ST B LONG BEACH CA 90805"), "unit_ne")

    def test_convention_22_a_number_after_a_route_word_is_the_route(self):
        text = lambda street: identity._record_text({"STREET_ADDRESS": street, "UNIT_CAT": "MH"})
        self.assertEqual(text("25849 HIGHWAY 74"), "25849 HIGHWAY 74")
        self.assertEqual(text("100 STATE ROUTE 99"), "100 STATE ROUTE 99")
        self.assertEqual(text("35109 SR-79 218"), "35109 SR-79 #218")  # SR-79 is the street, 218 the space
        self.assertEqual(text("13162 I-8 BUSINESS 78"), "13162 I-8 BUSINESS #78")
        self.assertEqual(text("19734 - AVENUE 18"), "19734 - AVENUE #18")
        self.assertEqual(text("19734 Avenue 18, Madera"), "19734 Avenue #18, Madera")  # the street part ends in the space
        self.assertEqual(identity.address_relation(text("19734 - AVENUE 18"), text("19734 Avenue 18, Madera")), "eq")
        a = {**record("25849 HIGHWAY 74\nPERRIS, CA 92570", permit="BMR2300339"), "UNIT_CAT": "MH"}
        b = {**record("25849 HIGHWAY 74", permit="BMR2300339"), "UNIT_CAT": "MH"}
        self.assertEqual(identity.relate(a, b, identity.build_context([a, b])).components["address"], "eq")

    def test_convention_13_a_directional_after_a_suffixless_street(self):
        rel = identity.address_relation
        self.assertEqual(rel("223 Rock River N", "223 N Rock River"), "eq")
        self.assertEqual(rel("223 Rock River N", "223 S Rock River"), "ne")

    def test_convention_16_a_street_missing_its_suffix_is_compared(self):
        """California City `7920 Great Cir` against `7920 Great Circle Dr.`: the pair reaches the table."""
        frame = pd.DataFrame([source(2022, "7920 Great Cir", permit="2022-06-10", JURS_TRACKING_ID=""),
                              source(2024, "7920 Great Circle Dr.", permit="2024-02-15", JURS_TRACKING_ID="")],
                             columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        relations = identity.build_row_identity(frame).relations
        self.assertEqual(relations[(1, 2)].verdict, "SAME")

    def test_item_4b_a_damaged_apn_leaves_the_parcels_unknown_whatever_the_priors_say(self):
        parcel = identity.parcel_relation
        self.assertEqual(parcel("052-280-021 through -023", "052-280-001", "052-390-002 through -061", "019-120-038"), "unknown")
        self.assertEqual(parcel("052-280-021", "052-280-001", "052-390-002", "019-120-038"), "differs")
        self.assertEqual(parcel("052-280-021 through -023", "052-280-001", "052-280-001", ""), "equal")

    def test_convention_19_a_word_without_digits_is_not_an_id_like_word(self):
        """Arcadia `ZCLR-ADU 23-0009` is one id with prefix ZCLRADU, so it does not join `SFADR 23-0009` in a census."""
        keys = list(identity.permit_key("ZCLR-ADU 23-0009"))
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0][2], "ZCLRADU")

    def test_count_flags_are_kept_on_the_surviving_row_of_a_later_merge(self):
        """Covina 165 W San Bernardino Rd: 1 (6 on 12-23) and 3 (4 on 12-23) differ in count and are compared before
        2 (4 on 12-19) merges row 3 away; the flag stays on row 1. Chino's order (merge first) has no flag."""
        def row(date, count):
            return source(2019, "165 W SAN BERNARDINO RD", completion=date, JURIS_NAME="COVINA", UNIT_CAT="SFA",
                          **{"NO_OTHER_FORMS_OF_READINESS": str(count), "CO_VLOW_INCOME_DR": str(count)})
        log = run([row("2019-12-23", 6), row("2019-12-19", 4), row("2019-12-23", 4)]).verification
        self.assertEqual({r["src"] for r in log if r["action"] == "row_deduplicated"}, {3})
        self.assertEqual({r["src"] for r in log if r["rule"] == "same_filing_count_differs"}, {1})


class InterpretedDateComparisonTests(unittest.TestCase):
    """rule 2: P6 compares a `date_interpreted` cell by its interpreted date; the output keeps the entered date."""
    prepare = staticmethod(_mat["prepare"])
    # row 3 of `shape`: its entitlement, entered 2028-07-10, is read as 2018-07-10
    entry = {"id": "9", "src": 3, "stage": "entitlement", "date_as_entered": "2028-07-10",
             "interpreted_date": "2018-07-10", "reason": "reviewed reading"}

    def placentia(self, year, address, ent, *, cat="SFD", tracking="TPM 2018-201", **fields):
        return source(year, address, ent=ent, permit="2022-08-24", JURIS_NAME="PLACENTIA", CNTY_NAME="Orange",
                      APN="336-291-01", PRIOR_APN="336-291-01", JURS_TRACKING_ID=tracking,
                      PROJECT_NAME="California Home", UNIT_CAT=cat, TENURE="Owner", **fields)

    def shape(self):
        """2234 California St as the records hold it: src 1 = 40113 (2022 ADU), src 2 = 41651 (2022 SFD), src 3 = 457658
        (2023 SFD, entitlement entered 2028-07-10, interpreted 2018-07-10), src 4 = 490161 (2023 ADU)."""
        return [self.placentia(2022, "2234 California", "2018-07-10", cat="ADU"),
                self.placentia(2022, "2234 California", "2018-07-10"),
                self.placentia(2023, "2234 California St", "2028-07-10", tracking="TPM 2018-201, SPR"),
                self.placentia(2023, "2234 California St", "2018-07-10", cat="ADU", tracking="TPM 2018-201, SPR, ADU")]

    def test_c6_24_placentia_sfd_entitlement_counts_once_in_2018(self):
        """The SFD entitlement counts once, from the earliest filing's copy: 41651 relocates, 457658 blanks."""
        _, result = self.prepare(self.shape(), readings=[self.entry])
        log = {r["src"]: r for r in result.verification if r["stage"] == "entitlement"
               and r["action"] in ("stage_relocated", "stage_blanked")}
        # one stale-carrier copy group (same compared date), not a rule 9 conflict between 2018-07-10 and 2028-07-10
        self.assertEqual({src: (r["action"], r["rule"]) for src, r in log.items() if src in (2, 3)},
                         {2: ("stage_relocated", "stale_carrier"), 3: ("stage_blanked", "stale_carrier")})
        self.assertEqual(log[3]["related_src"], 2)
        self.assertEqual(log[3]["stage_date"], "2028-07-10")  # the log keeps the entered date

    def test_c6_24_the_entered_date_stays_in_the_output_when_the_cell_counts(self):
        """Control: with no earlier copy, the interpreted cell relocates to 2018 and its row keeps `2028-07-10`."""
        _, result = self.prepare([self.shape()[2]], readings=[dict(self.entry, src=1)])
        cleaned = result.cleaned
        self.assertEqual([(y, d) for y, d in zip(cleaned["YEAR"], cleaned["ENT_APPROVE_DT1"].fillna("")) if d],
                         [("2018", "2028-07-10")])


class DateReadingEdgeCaseTests(unittest.TestCase):
    """RF1 (1): a `date-reading` edge case names its row by `row_key`/`copy` and supplies only the date rule 2 reads. The
    stage is then decided by the other rules, so it can still go uncounted; the case forces no count or year."""
    shape = InterpretedDateComparisonTests().shape

    def clean(self, rows, readings):
        """(verification log, cleaned frame) of `apply_stage_rules` on `rows` with a case file of `readings`: row index ->
        (stage, date as entered, date read)."""
        import os
        import tempfile
        frame = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        keys = engine.row_keys(frame)
        cases = [{"id": f"9{i}", "category": "date-reading", "decision": "reviewed reading", "evidence": "test",
                  "records": [{"row_key": keys[i], "copy": 1, "stage": stage, "date_as_entered": entered,
                               "interpreted_date": read}]}
                 for i, (stage, entered, read) in readings.items()]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"edge_cases": cases}, handle)
        try:
            cleaned, (verification, _) = engine.apply_stage_rules(frame.copy(), edge_cases=handle.name)
        finally:
            os.unlink(handle.name)
        return verification, cleaned

    def test_the_read_date_decides_the_stage_and_another_rows_copy_still_leaves_it_uncounted(self):
        """Rule 2 reads row 3's entitlement as 2018-07-10; rule 9 then keeps one count, so row 3 is blanked as the copy
        of row 2's 2018-07-10 entitlement. The case did not force row 3's count."""
        verification, _ = self.clean(self.shape(), {2: ("entitlement", "2028-07-10", "2018-07-10")})
        log = {r["src"]: r for r in verification if r["stage"] == "entitlement"
               and r["action"] in ("stage_relocated", "stage_blanked")}
        self.assertEqual({src: (r["action"], r["rule"]) for src, r in log.items() if src in (2, 3)},
                         {2: ("stage_relocated", "stale_carrier"), 3: ("stage_blanked", "stale_carrier")})
        flagged = [r for r in verification if r["rule"] == "date_interpreted"]
        self.assertEqual([(r["src"], r["stage"], r["stage_date"], r["destination_year"], r["note"]) for r in flagged],
                         [(3, "entitlement", "2028-07-10", 2018,
                           "date_interpreted: 2028-07-10 -> 2018-07-10: reviewed reading")])

    def test_without_the_case_the_entered_date_is_read_and_row_3_is_not_blanked_as_a_copy(self):
        """Control: with no date reading, row 3 keeps its entered date (2028), so the stale-carrier outcome is absent."""
        verification, _ = self.clean(self.shape(), {})
        self.assertEqual([r for r in verification if r["rule"] == "date_interpreted"
                          or (r["src"] == 3 and r["rule"] == "stale_carrier")], [])

    def test_a_date_reading_whose_cell_holds_another_date_stops_the_run(self):
        with self.assertRaisesRegex(ValueError, "2029-01-01"):
            self.clean(self.shape(), {2: ("entitlement", "2029-01-01", "2018-07-10")})


class Convention25Tests(unittest.TestCase):
    """Convention 25 (a)-(i): the pairs are the records of `archive/evidence-2026-11-29/c6_24_c7/b3_pairs.json`."""
    rel = staticmethod(identity.address_relation)

    PAIRS = (
        ("a", "1940 BEALE CI Lincoln, CA 95648", "1940 BEALE CI\nLincoln, CA 95648", "eq"),
        ("a", "1689 CAMINO VERDERA Lincoln, CA 95648", "1689 CAMINO VERDERA\nLincoln, CA 95648", "eq"),
        ("a", "8963 Road 240 Terra Bella, CA", "8963 Road 240\nTerra Bella, CA", "eq"),
        ("a", "5585 Road 37 Alpaugh, CA 93219", "5585 Road 37\nAlpaugh, CA 93219", "eq"),
        ("a control", "1940 BEALE CI Lincoln, CA 95648", "1940 BEALE CIR", "pre"),  # Revision 131: the tail strips although the other side has a suffix
        ("a control", "1940 BEALE CI LINCOLN", "1940 BEALE CI", "ne"),
        ("b", "150 B Well Water Lane", "150B Well Water Lane", "eq"),
        ("b", "3520A Cedar Ravine Road", "3520 A Cedar Ravine Road", "eq"),
        ("b control", "150 B Well Water Lane", "150 C Well Water Lane", "unit_ne"),
        ("b control", "100 A ST", "100 B ST", "ne"),
        ("b control", "123 N MAIN ST", "123 MAIN ST", "pre"),
        ("c", "2175 LARK WAY]", "2175   LARK WAY", "eq"),
        ("c", "2175 [LARK WAY", "2175 LARK WAY", "eq"),
        ("d", "13203 ROCKINGHORSE RD", "13203 ROCKING HORSE RD", "eq"),
        ("d", "3851 LE SAGE ST", "3851 LESAGE ST", "eq"),
        ("d control", "13203 ROCKING HORSE RD", "13203 ROCKING HORN RD", "ne"),
        ("e", "2005 MELODY LANE LOT E-11", "2005 Melody Lane Lot E11", "eq"),
        ("e control", "2005 MELODY LANE LOT E-11", "2005 Melody Lane Lot E12", "unit_ne"),
        ("f", "14282 W Monterey", "14282 W, MONTEREY", "eq"),
        ("f control", "14282 W, MONTEREY", "14282 E MONTEREY", "ne"),
        ("g", "8221/2STolandSt", "822 1/2 S Toland St", "eq"),
        ("g", "20231/2SReneDr", "2023 1/2 S Rene Dr", "eq"),
        ("g control", "8221/2STolandSt", "822 S Toland St", "ne"),
        ("h", "500 GRANDEZA ST", "500 GRANDEZA ST & A", "umiss"),
        ("h", "500 GRANDEZA ST & A", "500 GRANDEZA ST #A", "eq"),
        ("h control", "500 GRANDEZA ST & B", "500 GRANDEZA ST & A", "unit_ne"),
        ("h control", "MAIN ST & 3RD AVE", "3RD AVE & MAIN ST", "eq"),
        ("i", "34633 Ave, H", "34633 Ave H", "eq"),
        ("i", "34633 Ave, H", "34633 Avenue H", "eq"),
        ("i control", "34633 Ave, H", "34633 Ave, J", "ne"),
        ("note", "1592 Amador Street Now 255 Adams Avenue", "1592 Amador Street", "ne"),
    )

    def test_convention_25_each_shape(self):
        for shape, a, b, want in self.PAIRS:
            with self.subTest(shape=shape, a=a, b=b):
                self.assertEqual(self.rel(a, b), want)


class Round14Tests(unittest.TestCase):
    """rule 9's same-UNIT_CAT rung (Los Angeles 1609-1609 1/2 W 36th Pl) and rule 2 in rule 3's shared-event check."""

    def test_c6_15_the_2023_adu_is_owned_by_the_2021_adu(self):
        def row(year, cat, apn):
            return source(year, "1609-1609 1/2 W 36TH PL", permit="2021-09-15", completion="2023-11-26" if year == 2023 else "",
                          JURIS_NAME="LOS ANGELES", CNTY_NAME="Los Angeles", APN=apn, JURS_TRACKING_ID="20010-10000-05086", UNIT_CAT=cat)
        rows = [row(2021, "ADU", "5041016012"), row(2021, "SFD", "5041016012"), row(2023, "SFD", "5041016011"), row(2023, "ADU", "5041016011")]
        log = {r["src"]: (r["action"], r["rule"]) for r in run(rows).verification if r["stage"] == "permit"}
        self.assertEqual(log[3][0], "stage_blanked")
        self.assertEqual(log[4][0], "stage_blanked")  # the 2023 ADU is a copy of the 2021 ADU, not an only record

    def test_c6_24_c6_11_reads_the_interpreted_date(self):
        """A 2023 filing's entitlement entered 2028-07-10 (interpreted 2018-07-10) shares the event of its 2018 twin; the tenure
        differs, so only rule 3 (b) reads the pair as one house."""
        def row(date, tenure):
            return source(2023, "2234 California St", ent=date, JURIS_NAME="PLACENTIA", CNTY_NAME="Orange", APN="336-291-01",
                          JURS_TRACKING_ID="TPM 2018-201", PROJECT_NAME="California Home", TENURE=tenure)
        frame = pd.DataFrame([row("2018-07-10", "Owner"), row("2028-07-10", "Renter")], columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        interpreted = {(2, "entitlement"): "2018-07-10"}
        read = identity.build_row_identity(frame, interpreted=interpreted).relations[(1, 2)]
        self.assertEqual((read.verdict, read.evidence, read.entry_rule), ("NEAR", (), "same_permit_twice"))
        entered = identity.build_row_identity(frame).relations[(1, 2)]  # entered dates: no shared event
        self.assertEqual((entered.verdict, entered.entry_rule), ("TWO_UNITS", ""))

    def test_a_locality_tail_name_reaches_its_partner_in_blocking(self):
        """Anaheim 859485 vs 334794: `1041 N LINK 2101-2550, ANAHEIM, CA 92806` (214 units, 2023 filing) and `1041 N Link`
        (406 units, 2018 filing, same entitlement date). Convention 25(a) reads the first name as `LINK` plus a tail, so the
        pair is related; P6 rule 4 blanks the off-year conflicting value as `conflict_with_in_year_owner`."""
        count_col = engine.STAGES["entitlement"][2]
        rows = [source(2018, "1041 N Link", ent="2018-03-05", **{count_col: "406"}),
                source(2023, "1041 N LINK 2101-2550, ANAHEIM, CA 92806", ent="2018-03-05", **{count_col: "214"})]
        for row in rows:
            row["JURS_TRACKING_ID"] = ""
        frame = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        self.assertIn((1, 2), identity.build_row_identity(frame).relations)
        outcome = {r["src"]: (r["action"], r["rule"]) for r in run(rows).verification if r["stage"] == "entitlement"}
        self.assertEqual(outcome[2], ("stage_blanked", "conflict_with_in_year_owner"))

    def test_locality_tail_strips_when_the_other_address_has_a_suffix_word(self):
        """Convention 25(a), Revision 131: Lincoln `1337 MATLACK LINCOLN, CA 95648` vs `1337 MATLACK ST, LINCOLN, CA 95648`
        trims the first to `1337 MATLACK`; the suffix is then missing on that side, so the pair reads `pre`."""
        rel = identity.address_relation
        self.assertEqual(rel("1337 MATLACK LINCOLN, CA 95648", "1337 MATLACK ST, LINCOLN, CA 95648"), "pre")
        self.assertEqual(rel("1337 MATLACK ST, LINCOLN, CA 95648", "1337 MATLACK LINCOLN, CA 95648"), "pre")
        self.assertEqual(rel("1337 MATLACK LINCOLN, CA 95648", "1337 OTHER ST, LINCOLN, CA 95648"), "ne")

    def test_c6_25_overlapping_permit_id_sets_differ_and_a_subset_stays_equal(self):
        """Contra Costa 1540 Hillgrade Ave: `BIR24-003597; CDSU22-00024` against `BIR24-003597; CDSU24-00016` share one id and
        each holds one the other lacks, so the permits differ; `CDSU22-00024` alone is a subset of the first and stays equal."""
        keys = lambda text: identity.permit_key(text)
        relation = identity.permit_relation
        self.assertEqual(relation(keys("BIR24-003597; CDSU22-00024"), keys("BIR24-003597; CDSU24-00016")), "differs")
        self.assertEqual(relation(keys("BIR24-003597; CDSU22-00024"), keys("CDSU22-00024")), "equal")
        self.assertEqual(relation(keys("BIR24-003597; CDSU22-00024"), keys("BIR24-003597")), "equal")
        self.assertEqual(relation(keys("BIR24-003597; CDSU22-00024"), keys("CDSU22-00024; BIR24-003597")), "equal")
        a = {**record("1540 HILLGRADE AVE", permit="BIR24-003597; CDSU22-00024"), "YEAR": "2024"}
        b = {**record("1540 HILLGRADE AVE", permit="BIR24-003597; CDSU24-00016"), "YEAR": "2024"}
        found = identity.relate(a, b, identity.build_context([a, b]))
        self.assertEqual((found.verdict, found.components["permit"]), ("TWO_UNITS", "differs"))


if __name__ == "__main__":
    unittest.main()
