"""F2a: identity and address rule fixes of `openspec/changes/archive/2026-11-30-rule-fixes/2026-11-30-rule-fixes-proposal.md` (F1 rows 1-6, 9, 10; F0 C6-14,
C6-26; the `count_from` loader). Reader: whoever reviews the counts Diego publishes, who needs to know each named
home is read as the records say.

Every record is a whole row of `archive/evidence-2026-11-29/t10r14/prefilter.csv` (re-run 14's), stored in
`tests/fixtures/f2a_records.json` by `src` (the 1-based record number). An expected value here was read from those
records before the assertion was written; a count that depends on stage rules (F2b) is asserted as the identity
verdict that count needs, and the test says so.

Run against another engine copy with F2A_DATA_CLEANUP=<dir holding tablea2_parsefilter_repair.py, reference/>.
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("F2A_DATA_CLEANUP", REPO / "data-cleanup"))
RECORDS = json.loads((REPO / "tests" / "fixtures" / "f2a_records.json").read_text(encoding="utf-8"))["records"]


def path_load(name):
    spec = importlib.util.spec_from_file_location(name, DATA / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


identity = path_load("tablea2_parsefilter_repair")
engine = path_load("tablea2_parsefilter_repair")
_loader_spec = importlib.util.spec_from_file_location("f2a_loader", DATA / "tablea2_parsefilter_repair.py")
loader = importlib.util.module_from_spec(_loader_spec)
_loader_spec.loader.exec_module(loader)


def rec(src):
    return RECORDS[str(src)]


def relation(a, b, *group):
    """`relate` for records `a` and `b` with a context built from them and the other records of the group."""
    records = [rec(s) for s in dict.fromkeys((a, b, *group))]
    return identity.relate(rec(a), rec(b), identity.build_context(records))


def empty_cases_file():
    """A disambiguation file with no entries: the engine run is isolated from the shipped entries."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    handle.write("[]")
    handle.close()
    return handle.name


def run_engine(*srcs):
    """`apply_stage_rules` over the named records (positions are their order); returns (cleaned, typos)."""
    frame = pd.DataFrame([{c: v for c, v in rec(s).items() if c != "src"} for s in srcs], dtype="string")
    path = empty_cases_file()
    try:
        cleaned, (_, typos) = engine.apply_stage_rules(frame.copy(), disambiguation=path)
    finally:
        os.unlink(path)
    return cleaned, typos


class PrefixRuleTests(unittest.TestCase):
    """F1 row 1 (J3)."""

    def test_santa_barbara_pln_and_mst_at_one_address_and_apn_are_one_home(self):
        # 224691 PLN2018-00031 (2019 filing, completion 2019-10-10) and 512557 MST2018-00031 (2018 filing, permit
        # 2018-11-13): same address (2931 Lomita Rd), same APN 051-194-004, same UNIT_CAT ADU
        got = relation(224691, 512557)
        self.assertEqual(got.verdict, "SAME")
        self.assertEqual(got.components["permit"], "equal")
        self.assertEqual(got.components["address"], "eq")

    def test_sacramento_ir_and_dr_at_zero_unknown_are_two_permits(self):
        # 104659 IR18-327 (Novosel Secondary unit, ADU) and 825072 DR18-327 (Natomas Field Phase 3, SFD), both at
        # `0 UNKNOWN`, different APNs: a prefix difference away from one address and APN is a different permit
        self.assertEqual(relation(104659, 825072).components["permit"], "differs")


class AddressShapeTests(unittest.TestCase):
    """F1 rows 2, 3, 4 (conventions 21, 22, 25)."""

    def test_row_2_el_norte_tail_is_unit_99(self):
        # 429096 `1401 EL NORTE PKWY; #99`: a `; #99` tail is a unit designator of the complete first address
        address = identity._parse_address(rec(429096)["STREET_ADDRESS"])
        self.assertEqual(address.numbers, frozenset({"1401"}))
        self.assertEqual(address.designators, ("99",))
        self.assertEqual(identity.address_relation(rec(429096)["STREET_ADDRESS"], "1401 EL NORTE PKWY #99"), "eq")

    def test_row_3_yolo_cr_5_is_not_a_space_number(self):
        # 45269 `28818 CR 5`, UNIT_CAT MH: a number after CR is the route, not a space
        self.assertEqual(rec(45269)["UNIT_CAT"], "MH")
        self.assertEqual(identity._record_text(rec(45269)), "28818 CR 5")
        self.assertEqual(identity._parse_address(identity._record_text(rec(45269))).designators, ())

    def test_row_4_sacramento_1715_s_is_street_s(self):
        # 58953 `1715 S ,SACRAMENTO,CA` (17th & S Street Mixed Use): the city is the locality tail, so the lone
        # letter S is the street name
        address = identity._parse_address(rec(58953)["STREET_ADDRESS"])
        self.assertEqual((address.predir, address.name, address.suffix), ("", ("S",), ""))
        self.assertEqual(identity.address_relation(rec(58953)["STREET_ADDRESS"], "1715 S ST"), "pre")

    def test_row_4_c_numbered_label_keeps_the_address_after_it(self):
        # convention 25(c): `1) address - 1001 sumner ave` is house number 1001 (the spec's own example)
        address = identity._parse_address("1) address - 1001 sumner ave")
        self.assertEqual((address.numbers, address.name, address.suffix), (frozenset({"1001"}), ("SUMNER",), "AVE"))


class SuffixEntryTests(unittest.TestCase):
    """F1 row 5 (convention 16, `CICLE`)."""

    def test_ione_cicle_is_circle_and_the_other_tracking_id_stays_separate(self):
        # 375271 (2023 filing, id 2055, `CIRCLE`), 516194 (2024 filing, id 2055, `CICLE`), 852998 (2022 filing,
        # id 1928): same APN and entitlement 2022-12-22 on all three. The identity verdicts that give
        # entitlement 2, permit 1, completion 1: 2055's two records are one home, 1928 is another (C6-2)
        one = relation(375271, 516194, 852998)
        self.assertEqual((one.verdict, one.components["address"], one.suffix_entry), ("SAME", "eq", True))
        other = relation(852998, 375271, 516194)
        self.assertEqual((other.verdict, other.evidence), ("TWO_UNITS", ("permit_differs",)))

    def test_ione_cicle_is_logged_as_address_suffix_entry_on_the_cicle_record(self):
        _, typos = run_engine(375271, 516194, 852998)
        suffix = [t for t in typos if t["kind"] == "address_suffix_entry"]
        self.assertTrue(suffix)
        self.assertEqual({t["value_as_entered"] for t in suffix}, {"1348 RIVER RUN CICLE"})


class DesignatorTests(unittest.TestCase):
    """F1 row 6 (C6-19)."""

    def test_marin_a_and_aka_206a_are_one_adu(self):
        # 21315 `206 Hawthorne Avenue #A` (2023 filing) and 505145 `... AKA #206A` (2021 filing): same id 169085,
        # permit 2021-08-12 count 1 on both: the permit counts once when the pair is one home
        got = relation(21315, 505145)
        self.assertEqual((got.verdict, got.components["address"]), ("SAME", "eq"))

    def test_allesandro_range_designators_are_one_project(self):
        # 672357 and 906875 `#101-312` (2022 filing, twice) and 921994 `#1-25` (2025 filing): one id, permit
        # 2022-05-19 count 25 on all three: the pairs are one project, so the permit counts 25 once
        for first, second in ((672357, 921994), (906875, 921994), (672357, 906875)):
            with self.subTest(pair=(first, second)):
                got = relation(first, second, 672357, 906875, 921994)
                self.assertEqual((got.verdict, got.components["address"]), ("SAME", "eq"))


class OverlapAcrossFilingsTests(unittest.TestCase):
    """F1 row 9 (C6-25) and row 10 (C6-26)."""

    def test_los_gatos_topping_way_is_one_home(self):
        # 857302 (2023, D-21-009 + B21-0767) and 551424 (2024, D-21-009 + B21-0737): every stage date equal
        # (entitlement 2021-02-19, permit 2022-05-12); a shared id with an id on each side is one home across filings
        self.assertEqual(relation(857302, 551424).verdict, "SAME")
        # 279689 (2022) holds entitlement 2021-02-09 where 551424 holds 2021-02-19: the same stage with different
        # dates, so these two stay two projects (the plan says every date is equal; one record's is not)
        self.assertEqual(relation(279689, 551424).evidence, ("permit_differs",))
        groups = identity.build_row_identity(pd.DataFrame(
            [{c: v for c, v in rec(s).items() if c != "src"} for s in (279689, 551424, 703241, 857302)],
            dtype="string")).groups
        self.assertEqual([sorted(g) for g in groups], [[1, 2, 3, 4]])

    def test_c6_25_alone_escondido_951_e_4th_ave_is_one_home_across_filings(self):
        # 123334 (2022 filing, `PL22-0361/B3988`, entitlement 2022-11-01, permit 2022-12-06) and 367026 (2023, `PL22-0361/B22-3988`,
        # completion 2023-02-15 only): the shared planning id PL22-0361 and an id on each side. They hold no stage in
        # common, so no stage has different dates: one home under C6-25 across filings. C6-26 cannot decide it (no
        # shared stage), so this pair isolates C6-25.
        got = relation(123334, 367026)
        self.assertEqual((got.verdict, got.permit_one_char), ("SAME", False))

    def test_c6_25_guard_glendale_367_w_palmer_units_b_and_c_stay_two_across_filings(self):
        # 11443 (2023 filing, `367 W PALMER AVENUE, UNIT B`, BMULTI-001966-2022 + PADU-000372-2022) and 536175 (2024,
        # `UNIT C`, BMULTI-001968-2022 + the same PADU): entitlement 2023-09-27 and permit 2023-10-04 equal on both, so
        # no same-stage date differs. The 2023 filing also holds Unit C as its own record (12376), so a filing holds
        # both differing ids: the jurisdiction entered two, and the permits differ.
        got = relation(11443, 536175, 12376)
        self.assertEqual((got.verdict, got.evidence), ("TWO_UNITS", ("permit_differs",)))
        hidden = identity.build_context([rec(11443), rec(536175)])  # no filing shows both ids
        self.assertEqual(identity.relate(rec(11443), rec(536175), hidden).components["permit"], "equal")

    def test_c6_26_guard_glendale_2022_eleanore_dr_consecutive_permits_stay_two(self):
        # 11510 (2023 filing, BB2202772) and 22783 (2022 filing, BB2202773): one character apart, same address, same
        # entitlement 2022-03-01 and permit 2022-03-11. The 2022 filing also holds BB2202772 (21987), so a filing
        # holds both ids: two permits. With the filing contents hidden from the context the same pair merges, which
        # shows the guard alone decides it.
        got = relation(11510, 22783, 21987)
        self.assertEqual((got.verdict, got.evidence, got.permit_one_char), ("TWO_UNITS", ("permit_differs",), False))
        hidden = identity.build_context([rec(11510), rec(22783)])
        self.assertEqual(identity.relate(rec(11510), rec(22783), hidden).permit_one_char, True)

    def test_row_10_contra_costa_2072_alameda_diablo_one_char_id_is_one_home(self):
        # 35403 (2022 filing, CDSU22-00119) and 540584 (2024, `BIR23-002204; CDSU22-0011`): same address, ADU,
        # entitlement 2022-11-14 count 1 on both; no filing holds both CDSU ids; one character apart
        got = relation(35403, 540584, 421617)
        self.assertEqual((got.verdict, got.permit_one_char), ("SAME", True))

    def test_row_10_los_gatos_407_university_is_one_home(self):
        # 530047 (2024, D-23-005 + S-21-022) and 678972 (2025, D-24-005 + S-21-022 + B23-0332): entitlement
        # 2024-05-24 count 1 on both
        self.assertEqual(relation(530047, 678972, 329582).verdict, "SAME")

    def test_row_10_pleasant_hill_30_paradise_ln_is_one_home(self):
        # 61166 (2022, `PLN 21-0463/ 20211486`) and 470894 (2023, `PLN 21-0463/ 20211483`): entitlement 2021-11-18
        # and permit 2022-02-03 equal on both
        self.assertEqual(relation(61166, 470894, 503096).verdict, "SAME")

    def test_f0_c6_26_hanford_lodgepole_fy21_and_fy22_are_one_home_and_logged(self):
        # 44715 (2022 filing, FY21-2627) and 533925 (2021, FY22-2627): permit 2021-07-26 count 1 on both
        got = relation(44715, 533925)
        self.assertEqual((got.verdict, got.permit_one_char), ("SAME", True))
        cleaned, typos = run_engine(44715, 533925)
        logged = [t for t in typos if t["kind"] == "permit_id_one_char"]
        self.assertEqual({t["value_as_entered"] for t in logged}, {"FY22-2627"})
        self.assertEqual({t["interpreted_value"] for t in logged}, {"FY21-2627"})

    def test_consecutive_permits_held_by_one_filing_stay_two(self):
        # control for C6-26's guard: two ids one character apart that one filing holds both (the 2019 filing of
        # 12086/812112 holds BCB2112117 and BCB2112114 together) are not merged
        got = relation(12086, 812112)
        self.assertEqual((got.verdict, got.permit_one_char), ("TWO_UNITS", False))


class FloorAreaTests(unittest.TestCase):
    """F0 C6-14."""

    def test_modesto_440sqft_is_not_a_permit_id(self):
        # 13390 `SP #103 INSTALL 1728SQFT HOME W/440SQFT AWNING` and 502691 `SP #67 INSTALL 1288SQFT HOME W/440SQFT
        # AWNING` at 2307 Oakdale Rd: neither project name holds a permit id; BLD2022-01946 and BLD2022-01949 on
        # permit 2022-05-24 are two homes (the count 2 is F2b's)
        for src in (13390, 502691):
            self.assertEqual(identity._project_name_key(rec(src)["PROJECT_NAME"], (), rec(src)["STREET_ADDRESS"]), ())
        self.assertEqual(relation(13390, 502691).verdict, "TWO_UNITS")


class CountFromLoaderTests(unittest.TestCase):
    """The `count_from` entries (C6-18): parsed, matched strictly to records, exposed."""

    SONOMA_LA = (502131, 310788, 33840, 534207, 332537, 35569, 526275, 327915, 33841, 534895, 310789, 33842,
                 248551, 899002)
    COUNTED = {310788, 332537, 327915, 310789, 899002}

    def frame(self, srcs=SONOMA_LA):
        return pd.DataFrame([{c: v for c, v in rec(s).items() if c != "src"} for s in srcs], dtype="string")

    def entries(self):
        """The Sonoma and Washington Blvd entries (the frame holds only their records)."""
        return [e for e in loader.load_count_from() if e["counted"]["src"] in self.COUNTED]

    def test_the_shipped_entries_parse(self):
        raw = [e for e in json.loads((DATA / "reference" / "disambiguation_cases.json").read_text(encoding="utf-8"))
               if e["verdict"] == "count_from"]
        parsed = loader.load_count_from()
        self.assertEqual(len(parsed), len(raw))
        self.assertEqual({e["counted"]["src"] for e in parsed if e["juris"] in ("SONOMA", "LOS ANGELES")} & self.COUNTED,
                         self.COUNTED)
        self.assertEqual(len(self.entries()), 5)

    def test_pair_loader_and_disambiguation_index_still_read_the_file(self):
        self.assertFalse(any(r["verdict"] in ("count_from", "each_row_counts") for r in loader.load()))
        self.assertTrue(identity.load_disambiguation())

    def test_each_side_matches_its_record_and_src(self):
        matched = identity.match_count_from(self.frame(), self.entries(), source_positions=self.SONOMA_LA)
        by_counted = {m["counted"]: sorted(m["copies"]) for m in matched}
        self.assertEqual(by_counted[310788], [33840, 502131])
        self.assertEqual(by_counted[899002], [248551])

    def test_exposed_on_the_evidence_when_asked(self):
        path = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        entries = [e for e in json.loads((DATA / "reference" / "disambiguation_cases.json").read_text(encoding="utf-8"))
                   if e["verdict"] == "count_from" and e["counted"]["src"] in self.COUNTED]
        json.dump(entries, path)
        path.close()
        try:
            evidence = identity.build_row_identity(self.frame(), path.name, source_positions=self.SONOMA_LA,
                                                   match_count_entries=True)
        finally:
            os.unlink(path.name)
        self.assertEqual(len(evidence.count_from), 5)
        self.assertEqual(identity.build_row_identity(self.frame(), source_positions=self.SONOMA_LA).count_from, ())

    def test_a_side_with_no_record_raises(self):
        srcs = tuple(s for s in self.SONOMA_LA if s != 33840)
        with self.assertRaisesRegex(ValueError, "matches 0 records"):
            identity.match_count_from(self.frame(srcs), self.entries(), source_positions=srcs)

    def test_a_side_with_two_records_raises(self):
        srcs = (*self.SONOMA_LA, 33840)
        with self.assertRaisesRegex(ValueError, "matches 2 records"):
            identity.match_count_from(self.frame(srcs), self.entries(), source_positions=srcs)

    def test_a_src_that_is_not_the_matched_record_raises(self):
        positions = list(self.SONOMA_LA)
        positions[positions.index(310788)] = 310799
        with self.assertRaisesRegex(ValueError, "is not the matched record 310799"):
            identity.match_count_from(self.frame(), self.entries(), source_positions=positions)

    def test_a_malformed_entry_raises(self):
        entry = dict(self.entries()[0], verdict="count_from")
        entry["copies"] = []
        with self.assertRaisesRegex(ValueError, "lacks copies"):
            loader.parse_count_from([entry])
        entry = dict(self.entries()[0], verdict="count_from")
        entry["copies"] = [dict(entry["counted"])]
        with self.assertRaisesRegex(ValueError, "also a copy"):
            loader.parse_count_from([entry])


if __name__ == "__main__":
    unittest.main()
