import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from collections import Counter
from unittest.mock import patch

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", ROOT / "data-cleanup" / "tablea2_parsefilter_repair.py")
identity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(identity)
ENGINE_SPEC = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", ROOT / "data-cleanup" / "tablea2_parsefilter_repair.py")
engine = importlib.util.module_from_spec(ENGINE_SPEC)
ENGINE_SPEC.loader.exec_module(engine)


def record(address, *, county="Riverside", permit="", apn="", notes=""):
    return {
        "JURIS_NAME": "HEMET", "CNTY_NAME": county, "YEAR": "2025",
        "STREET_ADDRESS": address, "JURS_TRACKING_ID": permit, "APN": apn, "PRIOR_APN": "",
        "PROJECT_NAME": "", "UNIT_CAT": "SFD", "TENURE": "Owner", "NOTES": notes,
        "BP_ISSUE_DT1": "2025-04-06", "NO_BUILDING_PERMITS": "1",
        "ENT_APPROVE_DT1": "2025-04-06", "NO_ENTITLEMENTS": "1",
        "CO_ISSUE_DT1": "", "NO_OTHER_FORMS_OF_READINESS": "",
    }


def stage_case(a, b, stage, verdict):
    _, date, count = engine.STAGES[stage]
    entry = {"juris": a["JURIS_NAME"], "stage": stage, "verdict": verdict,
             "reason": "Reviewed stage pair", "source": "row-rule fixture"}
    for key, row in (("case", a), ("partner", b)):
        entry[key] = {
            "filing_year": row["YEAR"], "street_address": row["STREET_ADDRESS"], "apn": row["APN"],
            "jurs_tracking_id": row["JURS_TRACKING_ID"], "project_name": row["PROJECT_NAME"],
            "unit_cat": row["UNIT_CAT"], "tenure": row["TENURE"], "notes": row["NOTES"],
            "stage_date": row[date], "stage_count": row[count],
        }
    return entry


class P4IdentityTests(unittest.TestCase):
    def test_unnumbered_intersection_uses_source_positions_and_county(self):
        """Discover spellings of the same T2b location without crossing the county boundary."""
        frame = pd.DataFrame([
            record("MAIN ST & OAK AVE"),
            record("OAK AVENUE AND MAIN STREET"),
            record("OAK AVENUE AND MAIN STREET", county="Los Angeles"),
        ], index=[9, 9, -2])
        evidence = identity.build_row_identity(frame)
        self.assertEqual({pair: rel.verdict for pair, rel in evidence.relations.items()}, {(1, 2): "SAME"})
        self.assertEqual(evidence.groups, ((1, 2), (3,)))

    def test_candidate_group_retains_direct_two_unit_evidence(self):
        """A record with a blank permit can link to two records that remain distinct from each other."""
        frame = pd.DataFrame([record("123 MAIN ST", permit=p) for p in ("X-100", "", "X-101")])
        evidence = identity.build_row_identity(frame)
        self.assertEqual(evidence.groups, ((1, 2, 3),))
        self.assertEqual({pair: rel.verdict for pair, rel in evidence.relations.items()}, {
            (1, 2): "SAME", (1, 3): "TWO_UNITS", (2, 3): "SAME",
        })

    def test_filtered_rows_keep_prefilter_positions_and_exclude_invalid_filing_evidence(self):
        frame = pd.DataFrame([
            {**record(address, permit="X-100"), "YEAR": year}
            for year, address in (("2024", ""), ("2026", "12 MAIN ST"), ("2024", ""), ("2026", "14 MAIN ST"))
        ])
        self.assertIn("100", identity.build_row_identity(frame).context.projects_of(frame.iloc[0]).compact)
        eligible = frame.iloc[[0, 2]]
        evidence = identity.build_row_identity(eligible, source_positions=[1, 3])
        self.assertFalse(evidence.context.projects_of(eligible.iloc[0]).compact)
        self.assertEqual({pair: rel.verdict for pair, rel in evidence.relations.items()}, {(1, 3): "SAME"})
        self.assertEqual(evidence.groups, ((1, 3),))

    def test_same_parcel_does_not_link_unlabeled_rows(self):
        """Rows sharing only an APN stay separate for P5's independent unlabeled-copy rule."""
        evidence = identity.build_row_identity(pd.DataFrame([record("", apn="123000"), record("", apn="123")]))
        self.assertEqual(evidence.groups, ((1,), (2,)))
        self.assertFalse(any(rel.verdict != "UNRELATED" for rel in evidence.relations.values()))

    def test_case_verdict_keeps_its_stage_date_count_and_concat_directive(self):
        """An explicit permit ruling can override different addresses for precisely one stage."""
        records = [record("12 OAK AVE", notes="main unit"), record("94 CEDAR ST", notes="same project")]
        case = stage_case(*records, "permit", "one_unit_concat_notes")
        case["stage"] = "BP"
        with tempfile.TemporaryDirectory() as directory:
            case_path = Path(directory) / "cases.json"
            case_path.write_text(json.dumps([case]), encoding="utf-8")
            evidence = identity.build_row_identity(pd.DataFrame(records), case_path)
            key = (1, 2, "permit")
            self.assertEqual(evidence.case_verdicts, {key: "one_unit_concat_notes"})
            self.assertEqual(set(evidence.stage_relations), {key})
            self.assertEqual(evidence.stage_relations[key].verdict, "SAME")
            self.assertEqual(evidence.relations[(1, 2)].verdict, "UNRELATED")
            remapped = identity.build_row_identity(pd.DataFrame(records), case_path, source_positions=[4, 8])
            self.assertEqual(remapped.case_verdicts, {(4, 8, "permit"): "one_unit_concat_notes"})
            self.assertEqual(remapped.stage_relations[(4, 8, "permit")].verdict, "SAME")
            self.assertEqual(remapped.relations[(4, 8)].verdict, "UNRELATED")
            self.assertEqual(remapped.groups, ((4, 8),))
            for field, value in (("BP_ISSUE_DT1", "2025-04-07"), ("NO_BUILDING_PERMITS", "2")):
                with self.subTest(field=field):
                    changed = [records[0], {**records[1], field: value}]
                    evidence = identity.build_row_identity(pd.DataFrame(changed), case_path)
                    self.assertEqual(evidence.case_verdicts, {})
                    self.assertEqual(evidence.stage_relations, {})
                    self.assertEqual(evidence.groups, ((1,), (2,)))


def resolve(rows, *, case_path=None, source_positions=None):
    frame = pd.DataFrame(rows)
    cells = engine.build_cells(frame)
    if source_positions is not None:
        cells["src"] = cells["src"].map(dict(enumerate(source_positions, 1)))
    evidence = engine.build_row_identity(frame, case_path, source_positions=source_positions)
    return engine.resolve_rows(frame, cells, evidence, source_positions=source_positions), cells


def changes(result, action):
    return {src: change for src, dispositions in result.row_dispositions.items()
            for change in dispositions if change.action == action}


def counted_units(cells, result, stage, filing=None):
    keep = cells["stage"].eq(stage) & ~cells["src"].isin(changes(result, "row_deduplicated"))
    if filing is not None:
        keep &= cells["filing_year"].eq(filing)
    return cells.loc[keep, "count"].sum()


class C6CopiesTests(unittest.TestCase):
    """C6-1 (2026-11-29): a row identical to another except one blank column is a copy, whatever the column."""
    BLANK_COLUMNS = ("NOTES", "PRIOR_APN", "PROJECT_NAME", "FIN_ASSIST_NAME", "JURS_TRACKING_ID")

    def test_c6_1_one_blank_column_is_a_copy_in_any_column(self):
        for column in self.BLANK_COLUMNS:
            with self.subTest(column=column):
                intact = {**record("12 MAIN ST", permit="X-100"), "FIN_ASSIST_NAME": "FUND"}
                intact[column] = {"PRIOR_APN": "042-342-25", "JURS_TRACKING_ID": "X-100"}.get(column, "Value")
                for order in ((0, 1), (1, 0)):
                    rows = [(intact, {**intact, column: ""})[i] for i in order]
                    result, cells = resolve(rows)
                    survivor = order.index(0) + 1
                    dropped = changes(result, "row_deduplicated")
                    self.assertEqual({src: d.related_src for src, d in dropped.items()},
                                     {3 - survivor: survivor})
                    self.assertEqual(counted_units(cells, result, "permit"), 1)
                    rule = "blank_id_copy" if column == "JURS_TRACKING_ID" else "blank_field_copy"
                    self.assertEqual({d.rule for d in dropped.values()}, {rule})
                    typo, = result.copy_typos
                    self.assertEqual((typo.src, typo.related_src, typo.field, typo.value_as_entered, typo.rule),
                                     (3 - survivor, survivor, column, "", rule))

    def test_c6_1_two_blank_columns_or_different_values_are_not_copies(self):
        base = {**record("12 MAIN ST", permit="X-100"), "NOTES": "a", "PROJECT_NAME": "P"}
        for other in ({**base, "NOTES": "", "PROJECT_NAME": ""}, {**base, "NOTES": "b"}):
            result, cells = resolve([base, other])
            self.assertEqual(changes(result, "row_deduplicated"), {})
            self.assertEqual(counted_units(cells, result, "permit"), 2)

    def test_c6_1_blank_beside_two_intact_rows_merges_into_the_first_in_file_order(self):
        base = record("12 MAIN ST", permit="X-100")
        rows = [{**base, "NOTES": "a"}, {**base, "NOTES": "b"}, {**base, "NOTES": ""}]
        result, _ = resolve(rows)
        self.assertEqual({src: d.related_src for src, d in changes(result, "row_deduplicated").items()}, {3: 1})


class P5RowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = ROOT / "tests" / "fixtures" / "row_level_cases.json"
        cls.cases = json.loads(fixture.read_text(encoding="utf-8"))

    def test_t3_1_identified_copies_merge_and_unlabeled_copies_count(self):
        first = record("", permit="X-100")
        unnamed = record("")
        result, cells = resolve([first] * 3, source_positions=[1, 3, 5])
        dropped = changes(result, "row_deduplicated")
        self.assertEqual({src: verdict.related_src for src, verdict in dropped.items()}, {3: 1, 5: 1})
        self.assertEqual(counted_units(cells, result, "permit"), 1)

        # Keep the alternatives separate so the blank-ID copy rule has no intact partner.
        result, cells = resolve([unnamed] * 3, source_positions=[8, 9, 12])
        flags = changes(result, "record_flagged")
        self.assertEqual({src: verdict.rule for src, verdict in flags.items()},
                         dict.fromkeys((8, 9, 12), "unlabeled_identical_row"))
        self.assertEqual(counted_units(cells, result, "permit"), 3)
        # A T2b location can supply identity evidence without naming an individual unit.
        corner = record("MAIN ST & OAK AVE")
        corners, cells = resolve([corner] * 3)
        self.assertEqual(counted_units(cells, corners, "permit"), 3)
        self.assertEqual(set(changes(corners, "record_flagged")), {1, 2, 3})

    def test_t3_2_riverside_unlabeled_batches(self):
        template = record("N/A", apn="480010038")
        rows = [{**template, "BP_ISSUE_DT1": date}
                for date, batch in (("2025-04-06", 18), ("2025-04-07", 2), ("2025-04-09", 1))
                for _ in range(batch)]
        result, cells = resolve(rows)
        self.assertEqual(counted_units(cells, result, "permit"), 21)
        self.assertEqual({src: verdict.rule for src, verdict in changes(result, "record_flagged").items()},
                         dict.fromkeys(range(1, 21), "unlabeled_identical_row"))

    def test_t3_3_geocoder_columns_do_not_distinguish_rows(self):
        first = {**record("12 MAIN ST", permit="X-100"), "LATITUDE": "1", "LONGITUDE": "2", "SCORE": "90"}
        second = {**first, "LATITUDE": "3", "LONGITUDE": "4"}
        other_filing = {**second, "YEAR": "2024"}
        score = {**record("14 MAIN ST", permit="X-101"), "LATITUDE": "5", "LONGITUDE": "6", "SCORE": "90"}
        rows = [first, second, other_filing, score, {**score, "SCORE": "91"}]
        rows.append({**record("16 MAIN ST"), "LATITUDE": "7", "LONGITUDE": "8", "SCORE": "90"})
        result, cells = resolve(rows)
        dropped = changes(result, "row_deduplicated")
        self.assertEqual({src: change.related_src for src, change in dropped.items()}, {1: 2, 5: 4})
        self.assertEqual(counted_units(cells, result, "permit", 2025), 3)

    def test_t3_4_one_date_merge_and_evidence_of_two(self):
        first = record("12 MAIN ST", permit="X-100")
        second = {**first, "BP_ISSUE_DT1": "2025-08-19"}
        for leading in (first, {**first, "JURS_TRACKING_ID": ""}):
            with self.subTest(permit=leading["JURS_TRACKING_ID"]):
                # The blank case verifies that agreement of a permit cannot itself select a survivor.
                paired = [leading, {**second, "JURS_TRACKING_ID": leading["JURS_TRACKING_ID"]}]
                result, cells = resolve(paired)
                dropped = changes(result, "row_deduplicated")
                self.assertEqual(counted_units(cells, result, "permit"), 1)
                self.assertEqual(dropped[2].related_src, 1)
                self.assertIn("missing_fact=which date is true", dropped[2].note)
                with patch.object(engine, "SAME_FILING_ONE_DATE_DIFFERS", "separate_entries"):
                    separate, cells = resolve(paired)
                self.assertEqual(counted_units(cells, separate, "permit"), 2)

        witnesses = [{**first, "YEAR": "2024"}, {**second, "YEAR": "2024"}]
        result, cells = resolve([first, second, *witnesses])
        self.assertEqual(counted_units(cells, result, "permit", 2025), 2)
        result, cells = resolve([first, second, witnesses[1]])
        self.assertEqual(changes(result, "row_deduplicated")[1].related_src, 2)
        self.assertEqual(counted_units(cells, result, "permit", 2025), 1)

        ruling = stage_case(first, second, "permit", "two_units")
        with tempfile.TemporaryDirectory() as directory:
            case_path = Path(directory) / "cases.json"
            case_path.write_text(json.dumps([ruling]), encoding="utf-8")
            result, cells = resolve([first, second], case_path=case_path)
        self.assertEqual(counted_units(cells, result, "permit"), 2)

    def test_t3_5_two_changed_stage_dates_keep_both_rows(self):
        first = record("12 MAIN ST", permit="X-100")
        second = {**first, "ENT_APPROVE_DT1": "2025-04-07", "BP_ISSUE_DT1": "2025-08-19"}
        result, cells = resolve([first, second])
        self.assertEqual(counted_units(cells, result, "permit"), 2)
        self.assertEqual(counted_units(cells, result, "entitlement"), 2)

    def test_t3_5_overlapping_one_date_merges_cannot_join_two_date_distinctions(self):
        a = record("12 MAIN ST", permit="X-100")
        b = {**a, "ENT_APPROVE_DT1": "2025-04-07"}
        c = {**b, "BP_ISSUE_DT1": "2025-04-08"}
        # The other filing selects B over A. A and C still differ on two stages.
        witness = {**b, "YEAR": "2024"}
        result, cells = resolve([a, b, c, witness])
        self.assertEqual({src: change.related_src for src, change in changes(result, "row_deduplicated").items()},
                         {1: 2})
        self.assertEqual(counted_units(cells, result, "permit", 2025), 2)

    def test_t3_6_a_shared_cell_counts_twice_when_two_other_stage_dates_differ(self):
        first = {**record("12 MAIN ST", permit="X-100"), "CO_ISSUE_DT1": "2025-04-07",
                 "NO_OTHER_FORMS_OF_READINESS": "1"}
        second = {**first, "BP_ISSUE_DT1": "2025-08-19", "CO_ISSUE_DT1": "2025-09-20"}
        result, cells = resolve([first, second])
        self.assertEqual(counted_units(cells, result, "entitlement"), 2)
        self.assertEqual(cells.loc[cells["stage"].eq("entitlement"), "date"].unique().tolist(), ["2025-04-06"])

    def test_t3_7_one_character_date_uses_other_filing_then_in_year_then_file_order(self):
        for filing, a, b, survivor in (
            ("2021", "2021-03-04", "2021-03-05", 1),
            ("2022", "2021-03-04", "2021-03-05", 1),
            ("2023", "2022-09-23", "2023-09-23", 2),
        ):
            with self.subTest(filing=filing, dates=(a, b)):
                rows = [{**record("12 MAIN ST", permit="X-100"), "YEAR": filing, "BP_ISSUE_DT1": date}
                        for date in (a, b)]
                result, cells = resolve(rows)
                dropped = changes(result, "row_deduplicated")
                self.assertEqual({src: (change.rule, change.related_src) for src, change in dropped.items()},
                                 {3 - survivor: ("d1t", survivor)})
                self.assertEqual(counted_units(cells, result, "permit"), 1)

    def test_t3_8a_named_hemet_copy_compares_both_mirrored_fields(self):
        a, b = self.cases["hemet"]
        self.assertEqual(len(a), 69)
        self.assertEqual({name for name in a if a[name] != b[name]}, {"APN", "PRIOR_APN"})
        result, cells = resolve([a, b])
        self.assertEqual(counted_units(cells, result, "permit"), 1)
        self.assertEqual(changes(result, "row_deduplicated")[1].related_src, 2)
        self.assertEqual([(typo.src, typo.field, typo.value_as_entered) for typo in result.copy_typos],
                         [(1, "APN", "22197")])
        changed, cells = resolve([{**a, "SCORE": "different"}, b])
        self.assertEqual(changed.copy_typos, ())
        self.assertEqual(counted_units(cells, changed, "permit"), 2)

    def test_t3_8b_blank_tracking_id_copy_chooses_first_intact_row(self):
        first = {**record("12 MAIN ST", permit="X-100"), "SCORE": "90"}
        another = {**first, "JURS_TRACKING_ID": "X-101"}
        blank = {**first, "JURS_TRACKING_ID": " ", "SCORE": "91"}
        result, cells = resolve([first, blank])
        self.assertEqual(counted_units(cells, result, "permit"), 1)
        self.assertEqual([(t.src, t.related_src, t.field) for t in result.copy_typos], [(2, 1, "JURS_TRACKING_ID")])
        ambiguous, cells = resolve([first, another, blank])
        self.assertEqual(counted_units(cells, ambiguous, "permit"), 2)
        self.assertEqual(changes(ambiguous, "row_deduplicated")[3].related_src, 1)

    def test_t3_9_same_date_different_counts_flags_only_affected_rows(self):
        a = record("12 MAIN ST", permit="X-100")
        result, cells = resolve([a, {**a, "NO_BUILDING_PERMITS": "2"}, record("14 MAIN ST", permit="X-101")])
        self.assertEqual(counted_units(cells, result, "permit"), 4)
        self.assertEqual({src: verdict.rule for src, verdict in changes(result, "record_flagged").items()},
                         dict.fromkeys((1, 2), "same_filing_count_differs"))

    def test_t3_10_real_notes_decisions_are_exactly_scoped_to_the_filed_stage(self):
        cohorts = Counter()
        for case in self.cases["notes"]:
            with self.subTest(source=case["source"]):
                result, _ = resolve(case["rows"])
                expected = {(1, 2, stage): decision for stage, decision in case["expected"].items()}
                self.assertEqual(result.notes_dispositions, expected)
                self.assertEqual(changes(result, "row_deduplicated"), {})
                cohorts[(case["cohort"], "one_unit_concat_notes" in result.notes_dispositions.values())] += 1
        self.assertEqual(cohorts, {("samefile", True): 6, ("samefile", False): 50,
                                  ("collision", True): 3, ("collision", False): 22})


if __name__ == "__main__":
    unittest.main()
