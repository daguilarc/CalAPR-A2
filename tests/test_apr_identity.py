"""Identity function tests (T1): the identity section of `data-cleanup/tablea2_parsefilter_repair.py` is the one site that decides whether two
housing records name one unit. Reader: whoever changes it or imports it (T2-T7), and Diego, who publishes
the cleaned CSV. The fixture `tests/fixtures/identity_cases.json` is the authority for case contents;
no test here changes an expected value in it.

Checks: T1-1 single source, T1-2 clone grep, T1-3 fixture verdicts, T1-4 raw-string stub, T1-5 symmetry,
T1-8 project number end to end, T1-9 APN never links. T1-6 is in `test_apr_stages.py`, T1-7 is the
unchanged run of the existing tests that import `_norm_id`.
"""
import importlib.util
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
DATA_CLEANUP = REPO / "data-cleanup"
IDENTITY_PATH = DATA_CLEANUP / "tablea2_parsefilter_repair.py"
FIXTURE_PATH = REPO / "tests" / "fixtures" / "identity_cases.json"

_spec = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", IDENTITY_PATH)
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)

CASES = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["cases"]
_ENTRY_FIELDS = ("filing_year", "street_address", "apn", "jurs_tracking_id", "project_name", "unit_cat",
                 "tenure", "stage_date", "stage_count", "notes")


def _record_side(record):
    return {"filing_year": record["YEAR"], "street_address": record["STREET_ADDRESS"], "apn": record["APN"],
            "jurs_tracking_id": record["JURS_TRACKING_ID"], "project_name": record["PROJECT_NAME"],
            "unit_cat": record["UNIT_CAT"], "tenure": record["TENURE"], "stage_date": "", "stage_count": "",
            "notes": record["NOTES"]}


def _fixture_entry(entry):
    """A fixture disambiguation entry (flat `case_*` / `partner_*` fields) as an entry of
    `data-cleanup/reference/disambiguation_cases.json`."""
    return {"juris": entry["jurisdiction"], "stage": entry["stage"],
            "case": {f: entry["case_" + f] for f in _ENTRY_FIELDS},
            "partner": {f: entry["partner_" + f] for f in _ENTRY_FIELDS},
            "verdict": entry["diego_verdict"], "reason": entry["verdict_reason"], "source": "identity_cases.json"}


def context_of(case, module=None):
    """The `Context` the case states: its project-number tokens (`filing|token`) for the pair's jurisdiction
    and its disambiguation entries, written to a JSON file and read back through `load_disambiguation`.
    A case that gives a verdict and no entries (the two Riverside sites) gets one entry made from its own
    records."""
    module = module or engine
    stated = case["ctx"]
    juris = case["record_a"]["JURIS_NAME"].upper()
    projects = {}
    for token in stated["project_number_tokens"]:
        filing, text = token.split("|", 1)
        projects.setdefault((juris, filing), []).extend(module.permit_key(text))
    index = None
    if stated["disambiguation"]:
        verdict = stated["disambiguation"]["verdict"]
        entries = [_fixture_entry(e) for e in stated["disambiguation"]["entries"]] or [{
            "juris": case["record_a"]["JURIS_NAME"], "stage": "permit", "case": _record_side(case["record_a"]),
            "partner": _record_side(case["record_b"]), "verdict": verdict, "reason": "R-2", "source": "fixture"}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "entries.json"
            path.write_text(json.dumps(entries), encoding="utf-8")
            index = module.load_disambiguation(path)
    return module.Context(projects, index)


def decided_cases():
    return [c for c in CASES if c["expected_verdict"] in ("SAME", "NEAR", "TWO_UNITS", "UNRELATED")]


def mismatches(case, relation, module=None):
    """What differs between `relation` and the case's stated verdict, evidence, components and kinds."""
    out = []
    if relation.verdict != case["expected_verdict"]:
        out.append(("verdict", relation.verdict, case["expected_verdict"]))
    if set(relation.evidence) != set(case["expected_evidence"]):
        out.append(("evidence", sorted(relation.evidence), case["expected_evidence"]))
    for component, expected in case["expected_components"].items():
        if relation.components[component] != expected:
            out.append((component, relation.components[component], expected))
    if "expected_kinds" in case and set(relation.kinds) != set(case["expected_kinds"]):
        out.append(("kinds", sorted(relation.kinds), sorted(case["expected_kinds"])))
    return out


class FixtureVerdictTests(unittest.TestCase):
    def test_t1_3_every_case_matches_relate(self):
        """T1-3: Diego's cleaned counts rest on one identity verdict per pair; every fixture case's verdict,
        evidence, components, kinds and per-side readings equal `relate`'s."""
        self.assertGreaterEqual(len(decided_cases()), 60)
        for case in decided_cases():
            with self.subTest(case=case["id"]):
                a, b = case["record_a"], case["record_b"]
                relation = engine.relate(a, b, context_of(case))
                self.assertEqual(mismatches(case, relation), [])
                for side, readings in case.get("expected_sides", {}).items():
                    record = case["record_" + side]
                    got = {"tracking_permit": "present" if engine.permit_key(record["JURS_TRACKING_ID"]) else "missing",
                           "parcel": engine.parcel_state(record["APN"]),
                           "address": "m" if engine.address_missing(record["STREET_ADDRESS"]) else "ok"}
                    for name, expected in readings.items():
                        self.assertEqual(got[name], expected, (side, name))
                for pair in case.get("expected_unary", []):
                    left, right = (engine.permit_key(pair[s]) for s in ("left", "right"))
                    self.assertEqual(engine.permit_relation(left, right), pair["permit_key_relation"])
                for variant, expected in case.get("expected_address_variants", {}).items():
                    self.assertEqual(engine.address_relation(a["STREET_ADDRESS"], variant), expected, variant)

    def test_t1_5_symmetry(self):
        """T1-5: the verdict must not depend on which record the engine passes first."""
        for case in decided_cases():
            with self.subTest(case=case["id"]):
                ctx = context_of(case)
                self.assertEqual(engine.relate(case["record_a"], case["record_b"], ctx),
                                 engine.relate(case["record_b"], case["record_a"], ctx))

    def test_fixture_filing_flag_equals_the_records_filing(self):
        """`relate` reads "both records in one filing" from the records; the fixture states it, and the two
        agree on every case."""
        for case in CASES:
            with self.subTest(case=case["id"]):
                a, b = case["record_a"], case["record_b"]
                same = (a["JURIS_NAME"], a["CNTY_NAME"], a["YEAR"]) == (b["JURIS_NAME"], b["CNTY_NAME"], b["YEAR"])
                self.assertEqual(same, case["ctx"]["both_in_filing"])


class SingleSourceTests(unittest.TestCase):
    PAIR = next(c for c in CASES if c["id"] == "I08")          # permits differ, one address

    def test_t1_1_relate_sees_a_patched_permit_key(self):
        """T1-1: a second permit-key implementation in the engine would let two records be called one
        unit by one function and two by another; `relate` must call `engine.permit_key`."""
        calls = []

        def sentinel(value, project_numbers=()):
            calls.append(value)
            return (("SENTINEL", "SENTINEL"),)

        with patch.object(engine, "permit_key", sentinel):
            relation = engine.relate(self.PAIR["record_a"], self.PAIR["record_b"], context_of(self.PAIR))
        self.assertTrue(calls)
        self.assertEqual(relation.components["permit"], "equal")
        self.assertEqual(engine.relate(self.PAIR["record_a"], self.PAIR["record_b"],
                                             context_of(self.PAIR)).components["permit"], "differs")

    def test_t1_1_relate_sees_a_patched_address_relation(self):
        calls = []

        def sentinel(left, right):
            calls.append((left, right))
            return "unit_ne"

        with patch.object(engine, "address_relation", sentinel):
            relation = engine.relate(self.PAIR["record_a"], self.PAIR["record_b"], context_of(self.PAIR))
        self.assertTrue(calls)
        self.assertEqual(relation.components["address"], "unit_ne")

    def test_t1_1_project_number_predicate_sees_both_patched_functions(self):
        """T1-1: the project-number predicate (`build_context`) reads permit tokens through `permit_key` and
        tells addresses apart through `address_relation`. Two records on one address share no project
        number; with the sentinels (every address pair is `ne`, every id is one key) they do."""
        record = dict(self.PAIR["record_a"])
        records = [record, dict(record)]
        self.assertEqual(engine.build_context(records).project_numbers, {})
        key_calls, address_calls = [], []

        def key_sentinel(value, project_numbers=()):
            key_calls.append(value)
            return (("SENTINEL", "SENTINEL"),)

        def address_sentinel(left, right):
            address_calls.append((left, right))
            return "ne"

        with patch.object(engine, "permit_key", key_sentinel), \
                patch.object(engine, "address_relation", address_sentinel):
            records[1]["STREET_ADDRESS"] = record["STREET_ADDRESS"] + " other"
            context = engine.build_context(records)
        self.assertTrue(key_calls and address_calls)
        self.assertIn(("SENTINEL", "SENTINEL"), context.project_numbers[("LONG BEACH", "2021")])


def _raw_key(value, project_numbers=()):
    text = engine._text_stripped(value)
    return ((text, text),) if text else ()


def _raw_parcel(a_apn, a_prior, b_apn, b_prior):
    return "equal" if engine._text_stripped(a_apn) == engine._text_stripped(b_apn) else "differs"


def _raw_address(left, right):
    return "eq" if engine._text_stripped(left) == engine._text_stripped(right) else "ne"


class RawStringStubTests(unittest.TestCase):
    NAMED = ("I03", "I07-zeros", "I07-space", "I07-yearspace", "I07-lot-zero",
             "I13-suffix", "I13-compass", "I13-zip-city", "I14")

    def test_t1_4_raw_equality_stub_fails_the_normalization_cases(self):
        """T1-4: a fixture the raw-string comparison passes does not exercise normalization, and a
        normalization regression would go unseen. With permit, parcel and address compared by raw string
        equality, the named cases must fail."""
        by_id = {c["id"]: c for c in CASES}
        self.assertEqual(set(self.NAMED) - set(by_id), set())
        # C6-26 (a one-character id difference across filings is one home) is a separate rule that would read the raw
        # ids `B19-01177` / `B19-1177` as one home and hide a broken normalizer; the stub disables it so this test
        # isolates normalization.
        with patch.object(engine, "permit_key", _raw_key), \
                patch.object(engine, "parcel_relation", _raw_parcel), \
                patch.object(engine, "address_relation", _raw_address), \
                patch.object(engine, "_permit_one_char_apart", lambda *args: False):
            for case_id in self.NAMED:
                case = by_id[case_id]
                with self.subTest(case=case_id):
                    relation = engine.relate(case["record_a"], case["record_b"], context_of(case))
                    self.assertNotEqual(mismatches(case, relation), [])
        case = by_id["I03"]
        self.assertEqual(mismatches(case, engine.relate(case["record_a"], case["record_b"], context_of(case))), [])


def _unit(tracking, address, filing, apn="123456789", project=""):
    return {"JURIS_NAME": "PALMDALE", "CNTY_NAME": "Los Angeles", "YEAR": filing, "JURS_TRACKING_ID": tracking,
            "APN": apn, "PRIOR_APN": "", "STREET_ADDRESS": address, "PROJECT_NAME": project,
            "UNIT_CAT": "SFD", "TENURE": "Owner", "NOTES": ""}


class ProjectNumberTests(unittest.TestCase):
    def test_t1_8_a_project_number_is_one_in_every_filing_of_its_jurisdiction(self):
        """T1-8 (R2a, convention 2026-11-26): `SDP 18-006` sits on two addresses in the 2022 filing, so it is a
        project number in the 2023 filing too. Each filing's pair differing only by `SDP 18-006` against
        `B20-01560` on one address is SAME with evidence `()`. Control: where `SDP 18-006` sits on one address
        in every filing (no two-address filing), the same pair is TWO_UNITS with `permit_differs`."""
        frame = [
            _unit("SDP 18-006", "10 MAIN ST", "2022"), _unit("SDP 18-006", "20 OAK AVE", "2022"),
            _unit("B20-01560", "10 MAIN ST", "2022"),
            _unit("SDP 18-006", "30 ELM CT", "2023"), _unit("B20-01560", "30 ELM CT", "2023"),
        ]
        ctx = engine.build_context(frame)
        in_2022 = engine.relate(frame[0], frame[2], ctx)
        in_2023 = engine.relate(frame[3], frame[4], ctx)
        self.assertEqual((in_2022.verdict, in_2022.evidence), ("SAME", ()))
        self.assertEqual((in_2023.verdict, in_2023.evidence), ("SAME", ()))

        control = [
            _unit("SDP 18-006", "10 MAIN ST", "2022"), _unit("B20-01560", "10 MAIN ST", "2022"),
            _unit("SDP 18-006", "30 ELM CT", "2023"), _unit("B20-01560", "30 ELM CT", "2020"),
        ]
        control_ctx = engine.build_context(control)
        self.assertEqual(control_ctx.project_numbers, {})
        control_pair = engine.relate(control[2], control[3], control_ctx)
        self.assertEqual((control_pair.verdict, control_pair.evidence), ("TWO_UNITS", ("permit_differs",)))

    def test_t1_9_equal_apn_on_different_addresses_never_links(self):
        """T1-9: APN alone never links two records (Murrieta 949080005 on its many addresses, Mountain
        Quail 34404 and 34416): the pair is UNRELATED, with the parcels reading equal."""
        ids = [c["id"] for c in CASES if c["id"].startswith("APN-")]
        seen = {}
        for case in CASES:
            if case["id"] in ids and case["id"] != "APN-Murrieta-sameaddr":
                for side in ("record_a", "record_b"):
                    seen[(case[side]["APN"], case[side]["STREET_ADDRESS"].upper())] = case[side]
        murrieta = [r for (apn, _), r in seen.items() if apn == "949080005"]
        self.assertGreaterEqual(len(murrieta), 7)
        pairs = list(itertools.combinations(murrieta, 2)) + [tuple(r for (apn, _), r in seen.items() if apn == "384411008")]
        self.assertEqual(len(pairs[-1]), 2)
        ctx = engine.Context()
        for left, right in pairs:
            relation = engine.relate(left, right, ctx)
            self.assertEqual(relation.verdict, "UNRELATED", (left["STREET_ADDRESS"], right["STREET_ADDRESS"]))
            self.assertEqual(relation.components["parcel"], "equal")


def _unit_in(juris, tracking, address, filing, apn="123456789", project=""):
    record = _unit(tracking, address, filing, apn, project)
    record["JURIS_NAME"] = juris
    return record


class IntersectionTests(unittest.TestCase):
    def test_t2b_intersection_street_order_and_corner_qualifier(self):
        """The cleaner must recognize the same crossing across filings and connector spellings."""
        cases = (
            ("LIMONITE AVE AND SCHOLAR WAY", "SCHOLAR WAY & LIMONITE AVE"),
            ("SEC LIMONITE AVE AND SCHOLAR WAY", "LIMONITE AVE AND SCHOLAR WAY"),
            ("NEC KATELLA AVE. & ENTERPRISE DR.", "KATELLA AVE. & ENTERPRISE DR."),
            ("N/EAST CORNER DOMENIGONI PKWY & RICE ROAD", "RICE RD @ DOMENIGONI PKWY"),
            ("S/E CORNER OF E. CYPRESS RD. AND SELLERS AVE.", "SELLERS AVE & EAST CYPRESS ROAD"),
        )
        for a, b in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(engine.address_relation(a, b), "eq")

    def test_t2b_multistreet_description_keeps_all_parts(self):
        """The cleaner must distinguish a segment on Lariat Drive from one of its bounding crossings."""
        segment = "Lariat Drive between Flying C Road and Strolling Hills Road"
        self.assertEqual(engine.address_relation(segment, segment), "eq")
        self.assertEqual(engine.address_relation(segment, "Flying C Rd & Strolling Hills Rd"), "ne")

    def test_t2b_qualified_locations_do_not_become_plain_crossings(self):
        """The cleaner must retain distinctions carried by a street name or a description."""
        development = "SYCAMORE CREEK DRIVE IN THE LYTLE CREEK NORTH PLANNED DEVELOPMENT"
        cases = (
            ("PAIGE AVENUE AND 'E' STREET", "PAIGE AVENUE AND EAST STREET"),
            ("PAIGE AVENUE AND 'E' STREET, TULARE", "PAIGE AVENUE AND EAST STREET, TULARE"),
            ("EL DORADO STREET & CHILDS AVENUE UNIT: A", "CHILDS AVENUE UNIT: A & EL DORADO STREET"),
            ("EL DORADO STREET & CHILDS AVENUE UNIT EAST", "EL DORADO STREET & CHILDS AVENUE UNIT E"),
            (f"NORTHEAST CORNER OF GLEN HELEN PARKWAY AND {development}", f"{development} AND GLEN HELEN PARKWAY"),
            ("OAK ST PINE AVE AND ELM RD", "ELM RD AND OAK ST PINE AVE"),
        )
        for a, b in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(engine.address_relation(a, b), "ne")

    def test_t2b_qualified_crossing_normalizes_its_street_suffixes(self):
        """The cleaner still matches a spelling variant within a locality."""
        self.assertEqual(engine.address_relation(
            "PAIGE AVENUE AND E STREET, TULARE", "PAIGE AVE AND E ST, TULARE"), "eq")


class StreetSuffixRoleTests(unittest.TestCase):
    def test_t2b_suffix_normalization_preserves_street_type(self):
        """The cleaner must distinguish the final street types when a street name contains a suffix word."""
        self.assertEqual(engine.address_relation(
            "3900 VALLEY FREEWAY DRIVE", "3900 VALLEY FREEWAY ROAD"), "ne")

    def test_t2b_fused_street_normalizes_the_recognized_suffix(self):
        """The cleaner matches a fully fused address to its spaced form using the same street type."""
        self.assertEqual(engine.address_relation("585SLYONSTREET", "585 SLYON ST"), "eq")


class NoDigitAddressTests(unittest.TestCase):
    """Q1 and P1: a no-digit address is missing unless it passes the intersection rule.
    The cleaner uses this distinction to decide which records can link by address."""
    NO_DIGIT = ("N/A", "NULL", "NONE", "TBD", "NO ASSOCIATED ADDRESS", "SEE DESCRIPTION", "NA",
                "ADDRESSES TO BE ASSIGNED AT BUILDING PERMIT", "JOHNSON DR @ NORTHBANK")

    def test_q1_a_non_blank_address_with_no_digit_is_missing(self):
        for value in self.NO_DIGIT + ("", "999999 SEE DESCRIPTION"):
            with self.subTest(value=value):
                self.assertTrue(engine.address_missing(value))
        self.assertFalse(engine.address_missing("123 MAIN ST"))

    def test_q1_two_missing_addresses_never_compare_eq(self):
        for value in self.NO_DIGIT:
            with self.subTest(value=value):
                self.assertEqual(engine.address_relation(value, value), "m")
                self.assertEqual(engine.address_relation(value, "123 MAIN ST"), "m")

    def test_q1_same_permit_na_against_a_street_address_is_not_unrelated(self):
        """The address is missing, not `ne`: the shared permit links the pair across filings."""
        a = _unit("B20-01560", "N/A", "2022")
        b = _unit("B20-01560", "123 MAIN ST", "2023")
        relation = engine.relate(a, b, engine.build_context([a, b]))
        self.assertEqual(relation.components["address"], "m")
        self.assertNotEqual(relation.verdict, "UNRELATED")
        self.assertEqual(relation.verdict, "SAME")

    def test_q1_two_different_permits_both_na_in_one_filing_are_not_linked_by_address(self):
        a = _unit("B20-01560", "N/A", "2022", apn="")
        b = _unit("B21-00777", "N/A", "2022", apn="")
        relation = engine.relate(a, b, engine.build_context([a, b]))
        self.assertEqual(relation.components["address"], "m")
        self.assertEqual(relation.verdict, "UNRELATED")


class DesignatorAddressTests(unittest.TestCase):
    def test_t2b_lot_only_addresses_cannot_link_across_filings(self):
        """P4: the cleaner must distinguish different parcels labeled with the same short lot number."""
        a = _unit("N/A", "LOT 5", "2022", apn="111111111")
        b = _unit("N/A", "LOT 5", "2023", apn="222222222")
        relation = engine.relate(a, b, engine.Context())
        self.assertEqual(relation.components["address"], "m")
        self.assertEqual(relation.verdict, "UNRELATED")


class CoordinateAddressTests(unittest.TestCase):
    def test_t2b_same_coordinates_do_not_link_different_parcels(self):
        """P7: a coincident coordinate pair supplies no address evidence to the cleaner."""
        a = _unit("N/A", "32.7547852, -116.9508530", "2022", apn="111111111")
        b = _unit("N/A", "32.7547852, -116.9508530", "2023", apn="222222222")
        relation = engine.relate(a, b, engine.Context())
        self.assertEqual(relation.components["address"], "m")
        self.assertEqual(relation.verdict, "UNRELATED")


class ParcelComparisonTests(unittest.TestCase):
    def test_t2b_comparison_strips_leading_zeros(self):
        """P6: the cleaner sees equivalent APN digits when an export loses a leading zero."""
        self.assertEqual(engine.parcel_relation("07129318", "", "7129318", ""), "equal")

    def test_t2b_tab_separated_address_supplies_no_parcel_key(self):
        """A separator in pasted address text must not make its house number a usable parcel ID."""
        self.assertEqual(engine.parcel_relation("915\tHARVEST", "", "915", ""), "unknown")


class ProjectNameEvidenceTests(unittest.TestCase):
    """Q2 (openspec identity items 2 and 7: "A PROJECT_NAME that holds a permit id supplies it as equality
    evidence only"; Diego's coordinator ruled the text governs over fixture case RES-L1-19540-b). A different
    PROJECT_NAME permit id must not make a pair differ: 832 real pairs (`probe_pn_prevalence.out`)."""

    def _pair(self, track_a, name_a, track_b, name_b, address_b="10 MAIN ST"):
        a = _unit(track_a, "10 MAIN ST", "2022", project=name_a)
        b = _unit(track_b, address_b, "2022", project=name_b)
        return engine.relate(a, b, engine.build_context([a, b]))

    def test_q2_different_project_name_ids_do_not_differ(self):
        relation = self._pair("SFR", "B2207-232", "SFR", "B2207-236")
        self.assertEqual(relation.components["permit"], "missing")
        self.assertNotIn("permit", relation.kinds)
        self.assertNotIn("permit_differs", relation.evidence)

    def test_q2_a_tracking_id_against_a_different_project_name_id_does_not_differ(self):
        relation = self._pair("B20-01560", "", "SFR", "B2207-236")
        self.assertEqual(relation.components["permit"], "missing")
        self.assertNotIn("permit", relation.kinds)
        self.assertNotIn("permit_differs", relation.evidence)

    def test_q2_equal_project_name_ids_make_the_permit_equal(self):
        """Control: equality evidence is still read, and it can link a pair whose addresses are missing."""
        a = _unit("SFR", "N/A", "2022", apn="", project="B2207-232")
        b = _unit("SFR", "N/A", "2023", apn="", project="B2207-232")
        relation = engine.relate(a, b, engine.build_context([a, b]))
        self.assertEqual(relation.components["permit"], "equal")
        self.assertEqual(relation.verdict, "SAME")


class ProjectNumberScopeTests(unittest.TestCase):
    """Q4: attacks that survived the T1 audit (`audit/mutation/mutants1.out`, `mutants4.out`)."""

    def test_q4_m1_project_numbers_are_not_pooled_across_jurisdictions(self):
        """A token on two addresses in jurisdiction A is not a project number in jurisdiction B, where it sits
        on one address: B's pair differing by it stays TWO_UNITS with `permit_differs`."""
        frame = [
            _unit_in("PALMDALE", "SDP 18-006", "10 MAIN ST", "2022"), _unit_in("PALMDALE", "SDP 18-006", "20 OAK AVE", "2022"),
            _unit_in("LANCASTER", "SDP 18-006", "30 ELM CT", "2022"), _unit_in("LANCASTER", "B20-01560", "30 ELM CT", "2022"),
        ]
        ctx = engine.build_context(frame)
        self.assertEqual(set(ctx.project_numbers), {("PALMDALE", "2022")})
        pair = engine.relate(frame[2], frame[3], ctx)
        self.assertEqual((pair.verdict, pair.evidence), ("TWO_UNITS", ("both_in_filing", "permit_differs")))

    def test_q4_m2_spelling_variants_of_one_address_are_not_two_addresses(self):
        """`3633 BLUEBIRD DR` and `3633 Bluebird Drive` are one address: a token on both is not a project number."""
        frame = [_unit("B20-01560", "3633 BLUEBIRD DR", "2022"), _unit("B20-01560", "3633 Bluebird Drive", "2022")]
        self.assertEqual(engine.build_context(frame).project_numbers, {})
        control = [_unit("B20-01560", "3633 BLUEBIRD DR", "2022"), _unit("B20-01560", "3640 BLUEBIRD DR", "2022")]
        self.assertEqual(set(engine.build_context(control).project_numbers), {("PALMDALE", "2022")})

    def test_q4_a_parcel_match_never_links_records_whose_addresses_are_missing(self):
        for address in ("", "N/A", "999999 SEE DESCRIPTION"):
            with self.subTest(address=repr(address)):
                a = _unit("", address, "2022", apn="949080005")
                b = _unit("", address, "2023", apn="949080005")
                relation = engine.relate(a, b, engine.Context())
                self.assertEqual(relation.components["address"], "m")
                self.assertEqual(relation.components["parcel"], "equal")
                self.assertEqual(relation.verdict, "UNRELATED")


class C6PermitKeyTests(unittest.TestCase):
    """Identity item 2: letters-only words are dropped (J3), including words separated from the number."""

    def relation(self, a, b):
        return engine.permit_relation(engine.permit_key(a), engine.permit_key(b))

    def test_c6_class_d_letters_only_words_and_hash_are_dropped(self):
        for a, b in (("Permit # B-24-22", "B-24-22"), ("ADU #20-0131", "ADUP #20-0131"),
                     ("ADU 20-0123", "ADUP #20-0123")):
            with self.subTest(a=a, b=b):
                self.assertEqual(self.relation(a, b), "equal")

    def test_c6_class_d_controls(self):
        self.assertEqual(self.relation("Permit # B-24-22", "B-24-23"), "differs")
        self.assertEqual(self.relation("ADU #20-0131", "ADUP #20-0132"), "differs")
        self.assertEqual(engine.permit_key("#4"), ())
        self.assertEqual(engine.permit_key("Bldg 4"), ())
        self.assertEqual(engine.permit_key("ADU"), ())
        self.assertEqual(self.relation("BLDG-20-02580", "20-02580"), "equal")


class C6AddressConventionTests(unittest.TestCase):
    """Address conventions 9-12 (2026-11-29)."""

    def rel(self, a, b):
        return engine.address_relation(a, b)

    def test_convention_9_fractional_house_number_is_its_own_number(self):
        self.assertEqual(self.rel("5418 1/2 W SMILEY DR", "5418 W SMILEY DR"), "ne")
        self.assertEqual(self.rel("5418 1/2 W SMILEY DR", "5418 1/2 W SMILEY DR"), "eq")
        # a range naming both contains each (R7 membership: the cells share a list point)
        parsed = engine._parse_address("5418-5418 1/2 W SMILEY DR")
        self.assertEqual(parsed.numbers, frozenset({"5418", "5418 1/2"}))
        self.assertTrue(engine._parse_address("5418 1/2 W SMILEY DR").numbers <= parsed.numbers)
        self.assertTrue(engine._parse_address("5418 W SMILEY DR").numbers <= parsed.numbers)
        # a range is compared by its ends, so it is not equal to one member (12-16 against 12)
        self.assertEqual(self.rel("5418 1/2 W SMILEY DR", "5418-5418 1/2 W SMILEY DR"),
                         self.rel("12-16 MAIN ST", "12 MAIN ST"))

    def test_convention_10_bare_number_after_a_complete_street_is_a_designator(self):
        self.assertEqual(self.rel("11475 CENTRAL AVE 131", "11475 CENTRAL AVE 128"), "unit_ne")
        self.assertEqual(self.rel("11475 CENTRAL AVE 131", "11475 CENTRAL AVE #131"), "eq")
        self.assertEqual(self.rel("11475 CENTRAL AVE 131", "11475 CENTRAL AVE"), "umiss")
        self.assertEqual(self.rel("11475 CENTRAL AVE 131", "11475 CENTRAL"), "umiss")
        self.assertEqual(self.rel("123 MAIN ST 92501", "123 MAIN ST"), "eq")  # 5 digits: a zip, not a designator
        self.assertEqual(self.rel("123 MAIN ST 92501", "123 MAIN ST 92502"), "eq")
        self.assertEqual(self.rel("123 MAIN ST 131", "123 MAIN ST"), "umiss")  # 3 digits: a designator
        self.assertEqual(self.rel("12 HWY 99", "12 HWY 99"), "eq")  # no suffix before the number: not a designator

    def test_convention_11_hyphen_letter_after_the_house_number_is_a_designator(self):
        self.assertEqual(self.rel("15977-A SHANNON RD", "15977 SHANNON"), "umiss")
        self.assertEqual(self.rel("15977-A SHANNON RD", "15977-B SHANNON RD"), "unit_ne")
        self.assertEqual(self.rel("12770Torch St", "12770 TORCH ST"), "eq")  # convention 3 stays

    def test_convention_12_no_house_number_or_no_street_is_missing(self):
        for a, b in (("135", "107"), ("NORTH RICHMOND", "NORTH RICHMOND"), ("2905", "2905 GREFF RD"),
                     ("NORTH RICHMOND, CA 94801", "NORTH RICHMOND, CA 94801")):
            with self.subTest(a=a, b=b):
                self.assertEqual(self.rel(a, b), "m")
        # Item 1: street-only text with no digit at all is missing
        for text in ("Valley Boulevard", "Fuerte Dr", "NORTH RICHMOND"):
            self.assertEqual(self.rel(text, text), "m", text)
        # A street with a digit but no house number (`5TH ST`, `HWY 173`) compares on its normalized text (items 4 and 7), never as missing.
        self.assertEqual(self.rel("5th Street", "5TH ST"), "eq")
        self.assertEqual(self.rel("HWY 173", "HWY 173"), "eq")
        self.assertEqual(self.rel("NEEDHAM AVENUE LOT 7", "NEEDHAM AVE LOT 8"), "ne")
        # Relative-position text compares on its full description (P1 ruling 2026-11-28), not as missing.
        described = "Junipero Street 2NW of 3rd Avenue"
        self.assertEqual(self.rel(described, "JUNIPERO STREET 2NW OF 3RD AVE"), "eq")  # full text, order kept
        self.assertEqual(self.rel(described, "Junipero Street 2NE of 3rd Avenue"), "ne")
        # Pairs the coordinator named: one side has no street (no suffix word), so that side is a place
        # name / number alone (convention 12) and the pair is `m`; the other side is not itself missing.
        self.assertEqual(self.rel("Junipero 2 NW 3rd", described), "m")
        self.assertEqual(self.rel("225 Palisades Tract", "USFS Palisades Tract #24"), "m")
        self.assertEqual(self.rel("225 Palisades Tract", "225 Palisades Tract"), "eq")
        # controls: real addresses and intersections still compare
        self.assertEqual(self.rel("2905 GREFF RD", "2905 GREFF ROAD"), "eq")
        self.assertEqual(self.rel("2905 GREFF RD", "2906 GREFF RD"), "ne")
        self.assertEqual(self.rel("LIMONITE AVE AND SCHOLAR WAY", "SCHOLAR WAY & LIMONITE AVE"), "eq")


# ---------------------------------------------------------------------------
# Branch pins (task 3.1a). Each test reaches one branch that neither the full input nor any other test reaches, so
# a rewrite of `relate`, `_entry_rule`, `build_row_identity` or `resolve_cells` cannot change it unseen. Every
# expected value is what the unchanged engine (sha 93ca75c2...e780) returned when the test was written.
# ---------------------------------------------------------------------------

def _stage_unit(apn, **columns):
    """One record of the pair-rule tests: permit stage dated 2022-03-01 with count 1, then `columns` override."""
    record = _unit("B21-1", "10 MAIN ST", "2022", apn=apn)
    record.update({"ENT_APPROVE_DT1": "", "NO_ENTITLEMENTS": "", "BP_ISSUE_DT1": "2022-03-01", "NO_BUILDING_PERMITS": "1",
                   "CO_ISSUE_DT1": "", "NO_OTHER_FORMS_OF_READINESS": ""})
    record.update(columns)
    return record


def _read(a, b):
    relation = engine.relate(a, b, engine.build_context([a, b]))
    return relation.verdict, relation.evidence, relation.entry_rule


def _string_frame(rows):
    import pandas as pd
    return pd.DataFrame(rows, dtype="string")


def _read_all(evidence):
    return {pair: (r.verdict, r.evidence, r.entry_rule) for pair, r in evidence.relations.items()}


class BranchPinTests(unittest.TestCase):
    CO = {"CO_ISSUE_DT1": "2022-06-01", "NO_OTHER_FORMS_OF_READINESS": "1"}
    TWINS = [_stage_unit("111111111"), _stage_unit("222222222")]

    def test_branch_shared_completion_1569_completion_left_unshared(self):
        """`_shared_completion` 1569 if false: no completion date, unequal completion dates and a completion count
        other than 1 each leave the completion unshared."""
        shared_event = {"ENT_APPROVE_DT1": "2022-02-01", "NO_ENTITLEMENTS": "1"}
        cases = {
            "completion dates differ": (_stage_unit("1", **self.CO),
                                        _stage_unit("2", CO_ISSUE_DT1="2022-07-01", NO_OTHER_FORMS_OF_READINESS="1")),
            "completion count a is 2": (_stage_unit("1", CO_ISSUE_DT1="2022-06-01", NO_OTHER_FORMS_OF_READINESS="2"),
                                        _stage_unit("2", **self.CO)),
            "permit differs, no completion": (_stage_unit("1", **shared_event),
                                              _stage_unit("2", BP_ISSUE_DT1="2022-04-01", **shared_event)),
        }
        for name, (a, b) in cases.items():
            with self.subTest(name):
                self.assertEqual(_read(a, b), ("TWO_UNITS", ("both_in_filing",), ""))

    def test_branch_stage_values_differ_1591_a_zero_count_stage_does_not_differ(self):
        """`_stage_values_differ` 1591 if false: a stage dated on both records with count 0 on one of them does not
        make the stage values differ, in either order."""
        for count_a, count_b in (("0", "1"), ("1", "0")):
            with self.subTest(count_a=count_a, count_b=count_b):
                a = _stage_unit("1", ENT_APPROVE_DT1="2022-02-01", NO_ENTITLEMENTS=count_a)
                b = _stage_unit("2", ENT_APPROVE_DT1="2022-02-01", NO_ENTITLEMENTS=count_b)
                self.assertEqual(_read(a, b), ("NEAR", (), "same_permit_twice"))

    def test_branch_build_row_identity_2028_a_frame_missing_columns(self):
        """`build_row_identity` 2028 if false: a frame without `PRIOR_APN` and `NOTES` is read with those absent."""
        frame = _string_frame(self.TWINS).drop(columns=["PRIOR_APN", "NOTES"])
        evidence = engine.build_row_identity(frame)
        self.assertEqual(_read_all(evidence), {(1, 2): ("NEAR", (), "same_permit_twice")})
        self.assertEqual(evidence.groups, ((1,), (2,)))

    def test_branch_build_row_identity_2033_a_second_interpreted_date_in_one_column(self):
        """`build_row_identity` 2033 if false -> 2035: two interpreted dates in one date column write into the one
        copy of the column; the caller's frame keeps the entered dates."""
        rows = [_stage_unit(apn, ENT_APPROVE_DT1=date, NO_ENTITLEMENTS="1", BP_ISSUE_DT1="", NO_BUILDING_PERMITS="")
                for apn, date in (("111111111", "2032-07-10"), ("222222222", "2042-07-10"))]
        frame = _string_frame(rows)
        one = engine.build_row_identity(frame, interpreted={(1, "entitlement"): "2022-07-10"})
        two = engine.build_row_identity(frame, interpreted={(1, "entitlement"): "2022-07-10",
                                                            (2, "entitlement"): "2022-07-10"})
        self.assertEqual(_read_all(one), {(1, 2): ("TWO_UNITS", ("both_in_filing",), "")})
        self.assertEqual(_read_all(two), {(1, 2): ("NEAR", (), "same_permit_twice")})
        self.assertEqual(frame["ENT_APPROVE_DT1"].tolist(), ["2032-07-10", "2042-07-10"])

    def test_branch_build_row_identity_2045_source_positions_of_the_wrong_length(self):
        """`build_row_identity` 2045 -> 2046: one source position for two rows raises ValueError."""
        with self.assertRaisesRegex(ValueError, "source_positions must have one position per eligible row"):
            engine.build_row_identity(_string_frame(self.TWINS), source_positions=(5,))

    def test_branch_build_row_identity_2051_count_entries_matched_against_the_shipped_case_file(self):
        """`build_row_identity` 2051 if is None: `match_count_entries` with no case-file path reads the shipped file,
        whose first `count_from` side has no record in a two-row frame."""
        with self.assertRaisesRegex(ValueError, "count_from side matches 0 records, not one"):
            engine.build_row_identity(_string_frame(self.TWINS), match_count_entries=True)

    def test_branch_build_row_identity_2054_an_empty_frame_with_case_entries(self):
        """`build_row_identity` 2054 if false: a case file with entries and a frame with no rows match no case."""
        case = {"filing_year": "2022", "street_address": "10 MAIN ST", "jurs_tracking_id": "B21-1", "project_name": "",
                "unit_cat": "SFD", "tenure": "Owner", "stage_date": "", "stage_count": "", "notes": ""}
        entries = [{"juris": "PALMDALE", "stage": "permit", "case": {**case, "apn": "111111111"},
                    "partner": {**case, "apn": "222222222"}, "verdict": "one_unit", "reason": "pin", "source": "pin"}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "entries.json"
            path.write_text(json.dumps(entries), encoding="utf-8")
            evidence = engine.build_row_identity(_string_frame(self.TWINS).iloc[0:0], path)
        self.assertEqual((evidence.relations, evidence.groups, evidence.case_verdicts, evidence.positions),
                         ({}, (), {}, ()))

    def test_branch_build_context_1447_a_dataframe_argument(self):
        """`build_context` 1447 if true: a DataFrame of three records gives the context its records give: `P-77` on two
        addresses of one filing is a project number in both filings, and `30 ELM ST A` is a unit-letter street."""
        import pandas as pd
        records = [_unit("B21-1 P-77", "10 MAIN ST", "2022"), _unit("B21-2 P-77", "20 OAK AVE", "2022", apn="987654321"),
                   _unit("B21-3", "30 ELM ST A", "2023")]
        for name, frame in (("object", pd.DataFrame(records)), ("string", _string_frame(records))):
            with self.subTest(name):
                ctx = engine.build_context(frame)
                self.assertEqual({scope: (keys.compact, keys.numeric, keys.drop_codes)
                                  for scope, keys in ctx.project_numbers.items()},
                                 {("PALMDALE", "2022"): ({"77": {"P"}}, {"77": {"P"}}, frozenset()),
                                  ("PALMDALE", "2023"): ({"77": {"P"}}, {"77": {"P"}}, frozenset())})
                self.assertEqual(ctx.drop_codes, {})
                self.assertEqual(ctx.filing_ids, {("PALMDALE", "LOS ANGELES", "2022"): {"P77", "B211", "B212"},
                                                  ("PALMDALE", "LOS ANGELES", "2023"): {"B213"}})
                self.assertEqual(ctx.address_ids, {("PALMDALE", frozenset({"10"}), ("MAIN",)): {"P77", "B211"},
                                                   ("PALMDALE", frozenset({"20"}), ("OAK",)): {"P77", "B212"},
                                                   ("PALMDALE", frozenset({"30"}), ("ELM",)): {"B213"}})
                self.assertEqual(ctx.unit_letter_streets, {("PALMDALE", frozenset({"30"}), ("ELM",), "ST")})
                self.assertEqual(ctx.disambiguation, {})

    def test_branch_effective_addresses_1245_1247_a_notes_designator_replaces_the_address_designator(self):
        """`_effective_addresses` 1245 and 1247 if true, through `relate`: `10 MAIN ST` with NOTES `UNIT 5` takes `5`
        as its designator against `10 MAIN ST UNIT 6`, in either order (1245 as `a`, 1247 as `b`)."""
        noted = {**_unit("B21-1", "10 MAIN ST", "2022"), "NOTES": "UNIT 5"}
        other = _unit("B21-1", "10 MAIN ST UNIT 6", "2022")
        for name, (a, b) in (("notes first", (noted, other)), ("notes second", (other, noted))):
            with self.subTest(name):
                relation = engine.relate(a, b, engine.build_context([a, b]))
                self.assertEqual((relation.verdict, relation.evidence, relation.components, relation.kinds,
                                  relation.designator_equal, relation.entry_rule),
                                 ("TWO_UNITS", ("both_in_filing",),
                                  {"permit": "equal", "parcel": "equal", "address": "unit_ne", "category": "equal",
                                   "tenure": "equal"}, frozenset({"unit_suffix"}), False, ""))

    def test_branch_effective_addresses_1241_a_missing_address_with_a_notes_designator(self):
        """`_effective_addresses` 1241 if is None, through `relate`: a record with NOTES `UNIT 5` and a blank,
        numberless or placeholder street against `10 MAIN ST UNIT 6` compares the unreplaced addresses (`m`)."""
        other = _unit("B21-1", "10 MAIN ST UNIT 6", "2022")
        for street in ("", "MAIN ST", "N/A"):
            noted = {**_unit("B21-1", street, "2022"), "NOTES": "UNIT 5"}
            for name, (a, b) in (("notes first", (noted, other)), ("notes second", (other, noted))):
                with self.subTest(street=street, order=name):
                    relation = engine.relate(a, b, engine.build_context([a, b]))
                    self.assertEqual((relation.verdict, relation.evidence, relation.components, relation.kinds,
                                      relation.designator_equal, relation.entry_rule),
                                     ("SAME", (), {"permit": "equal", "parcel": "equal", "address": "m",
                                                   "category": "equal", "tenure": "equal"}, frozenset(), False, ""))

    def test_branch_resolve_rows_c6_1_an_earlier_copy_is_not_the_intact_row(self):
        """`resolve_rows` C6-1 intact-row search (the `positions[o] not in removed` test false): row 1 (APN blank) is
        merged into row 2 as a blank-APN copy first; at PROJECT_NAME, row 1 leads the group of rows 1, 3 and 4 (equal but
        for PROJECT_NAME), so the intact row is row 4, not the removed row 1, and row 3 (PROJECT_NAME blank) merges into
        it."""
        rows = [_stage_unit("", PROJECT_NAME="ALPHA"), _stage_unit("123456789", PROJECT_NAME="ALPHA"),
                _stage_unit("", PROJECT_NAME=""), _stage_unit("", PROJECT_NAME="BETA")]
        frame = _string_frame(rows)
        cells = engine.build_cells(frame)
        result = engine.resolve_rows(frame, cells, engine.build_row_identity(frame))
        merged = {src: (change.rule, change.related_src) for src, changes in result.row_dispositions.items()
                  for change in changes if change.action == "row_deduplicated"}
        self.assertEqual(merged, {1: ("blank_field_copy", 2), 3: ("blank_field_copy", 4)})
        self.assertEqual([(typo.src, typo.related_src, typo.field, typo.rule) for typo in result.copy_typos
                          if typo.rule == "blank_field_copy"],
                         [(1, 2, "APN", "blank_field_copy"), (3, 4, "PROJECT_NAME", "blank_field_copy")])


if __name__ == "__main__":
    unittest.main()
