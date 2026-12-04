"""F2b: stage-level rule fixes of `openspec/changes/archive/2026-11-30-rule-fixes/2026-11-30-rule-fixes-proposal.md` (F1 rows 7, 8, 9, 12, 13; the F1b per-case
settlements; F0 C6-14; the hand decisions). Reader: whoever reviews the counts Diego publishes, who needs each named
home counted as the records say.

Every record is a whole row of `archive/evidence-2026-11-29/t10r14/prefilter.csv` (re-run 14's), stored in
`tests/fixtures/f2b_records.json` by `src` (the 1-based record number) with its non-empty fields. An expected value was
reproduced from those records (`archive/evidence-2026-11-30/f2b/reproduce.out`) before its assertion was written; it is
never read off an engine run. A count is read from the cleaned frame: the sum of a stage's count over the rows that
carry the stage date.

A `count_from` entry names its records by `src`, the record's position in the full input. A frame of a few records puts
them at other positions, so `case_file` remaps each shipped entry's `src` values to the frame's positions and keeps only
entries whose records are all in the frame (their raw values are the shipped ones).

Tests marked `expectedFailure` hold a value the records give and the engine does not yet produce; each names the rule it
lacks. They turn into an unexpected success, and fail the suite, once the engine delivers.

Run against another engine copy with F2B_DATA_CLEANUP=<dir holding tablea2_parsefilter_repair.py, reference/>.
"""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("F2B_DATA_CLEANUP", REPO / "data-cleanup"))
FIXTURE = json.loads((REPO / "tests" / "fixtures" / "f2b_records.json").read_text(encoding="utf-8"))
COLUMNS, RECORDS, CASES = FIXTURE["columns"], FIXTURE["records"], FIXTURE["cases"]
STAGE_COLUMNS = {"entitlement": ("ENT_APPROVE_DT1", "NO_ENTITLEMENTS"), "permit": ("BP_ISSUE_DT1", "NO_BUILDING_PERMITS"),
                 "completion": ("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS")}


def path_load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


engine = path_load("f2b_engine", DATA / "tablea2_parsefilter_repair.py")
loader = path_load("f2b_loader", DATA / "tablea2_parsefilter_repair.py")
SHIPPED = json.loads((DATA / "reference" / "disambiguation_cases.json").read_text(encoding="utf-8"))
UNPOSITIONED = {"count_from", "each_row_counts"}


def frame_of(case):
    """The case's records in `src` order as a text frame of every column (a missing field is empty)."""
    srcs = sorted(CASES[case])
    return srcs, pd.DataFrame([{c: RECORDS[str(s)].get(c, "") for c in COLUMNS} for s in srcs], dtype="string")


def case_file(srcs, frame):
    """The shipped hand decisions with each `count_from` entry that fits the frame remapped to the frame's positions; an
    `each_row_counts` entry is kept when the frame holds its jurisdiction. An engine whose loader predates the two kinds gets none."""
    position = {s: i + 1 for i, s in enumerate(srcs)}
    jurisdictions = set(frame["JURIS_NAME"])
    kept = []
    for entry in SHIPPED:
        kind = entry["verdict"]
        if kind not in UNPOSITIONED:
            kept.append(entry)
        elif not hasattr(loader, "load_count_from"):
            continue
        elif kind == "count_from":
            sides = [entry["counted"], *entry["copies"]]
            if all(side["src"] in position for side in sides):
                kept.append({**entry, "counted": {**entry["counted"], "src": position[entry["counted"]["src"]]},
                             "copies": [{**side, "src": position[side["src"]]} for side in entry["copies"]]})
        elif entry["juris"] in jurisdictions:
            kept.append(entry)
    handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(kept, handle)
    handle.close()
    return handle.name


def run(case):
    """`apply_stage_rules` over the named case's records; returns (cleaned, typos)."""
    srcs, frame = frame_of(case)
    path = case_file(srcs, frame)
    try:
        cleaned, (_, typos) = engine.apply_stage_rules(frame.copy(), disambiguation=path)
    finally:
        os.unlink(path)
    return cleaned, typos


def counted(cleaned, stage, date=None, address=None, unit_cat=None):
    """The stage's count summed over the cleaned rows that carry `date` (any date when None), optionally only the rows whose
    street address matches the regular expression `address` or whose UNIT_CAT is `unit_cat`."""
    date_col, count_col = STAGE_COLUMNS[stage]
    mask = cleaned[date_col].astype("string").fillna("").ne("") if date is None else cleaned[date_col].astype("string").eq(date)
    if address is not None:
        mask &= cleaned["STREET_ADDRESS"].astype("string").str.contains(address, regex=True, case=False)
    if unit_cat is not None:
        mask &= cleaned["UNIT_CAT"].astype("string").eq(unit_cat)
    return int(pd.to_numeric(cleaned.loc[mask.fillna(False), count_col], errors="coerce").fillna(0).sum())


def logged(typos, kind, stage=None, entered=None):
    return [t for t in typos if t["kind"] == kind and (stage is None or t["stage"] == stage)
            and (entered is None or t["value_as_entered"] == entered)]


class ProjectRowsTests(unittest.TestCase):
    """F1 row 7 (C6-20) and the `two_units` entries (R7)."""

    def test_yuba_2557_river_oaks_blvd_counts_48_permits(self):
        # the 2022 filing holds the five buildings' project rows, 8 + 12 + 8 + 8 + 12 = 48 (255368, 271754, 274375, 274376,
        # 849091); the 2025 filing repeats four of the building permits as single homes (694243, 720663, 721062, 721124)
        cleaned, _ = run("yuba")
        self.assertEqual(counted(cleaned, "permit", "2022-12-14"), 48)

    def test_bell_gardens_cassandra_completion_counts(self):
        # 436401 (6538 Cassandra, 2022 filing, completion 2022-02-24, 1) and 80903 (6033 B Buell, 2021 filing, same date, 2) are
        # a `two_units` pair; both name the project `ADU`, which must not make Buell's 2 swallow Cassandra's 1
        cleaned, _ = run("bell_gardens")
        self.assertEqual(counted(cleaned, "completion", "2022-02-24", address="CASSANDRA"), 1)

    def test_bell_gardens_buell_keeps_its_two(self):
        cleaned, _ = run("bell_gardens")
        self.assertEqual(counted(cleaned, "completion", "2022-02-24", address="BUELL"), 2)

    def test_pacifica_887_san_pedro_terrace_completion_counts(self):
        # 870086 (887, 2020 filing, completion 2020-05-22, 1) against 527704 (899, 2021 filing, same date, 2): a `two_units` pair
        cleaned, _ = run("pacifica")
        self.assertEqual(counted(cleaned, "completion", "2020-05-22", address="887 SAN PEDRO"), 1)

    def test_pacifica_899_san_pedro_terrace_keeps_its_two(self):
        cleaned, _ = run("pacifica")
        self.assertEqual(counted(cleaned, "completion", "2020-05-22", address="899 SAN PEDRO"), 2)


class PlaceholderAddressTests(unittest.TestCase):
    """F1 rows 8 and 12 (C6-1, C6-21): rows with no permit id and no street address with a house number are counted one per row."""

    def test_chino_see_description_2020_filing_permit_2019_10_17_counts_6(self):
        # 90612, 91051, 91052, 92263, 92593, 823648: six rows of project number 19952, count 1, permit 2019-10-17, in the 2020 filing
        cleaned, _ = run("chino_19952_2020")
        self.assertEqual(counted(cleaned, "permit", "2019-10-17", address="SEE DESCRIPTION"), 6)

    def test_chino_see_description_tracking_20008_permit_2020_09_17_counts_2(self):
        # 90739 (APN 999999999) and 92787 (APN 9999999999): both placeholders, so neither row is a copy of the other
        cleaned, _ = run("chino_20008_2020")
        self.assertEqual(counted(cleaned, "permit", "2020-09-17", address="SEE DESCRIPTION"), 2)

    def test_chino_linden_ln_copies_count_once(self):
        # 529763 (2024), 758827 and 797364 (2025): 16117 Linden Ln, project number 20312, one house in three filings
        cleaned, _ = run("chino_linden")
        self.assertEqual(counted(cleaned, "entitlement", "2022-10-17", address="16117 LINDEN"), 1)
        self.assertEqual(counted(cleaned, "permit", "2024-09-18", address="16117 LINDEN"), 1)

    def test_chino_solaire_way_one_completion(self):
        # 228806 and 231273 (11516 Solaire Way, 2018 filing): completions 2018-01-24 and 2018-01-12, project number 18982: one house
        cleaned, _ = run("chino_solaire_festival")
        self.assertEqual(counted(cleaned, "completion", address="11516 SOLAIRE"), 1)

    def test_chino_festival_st_one_completion(self):
        # 217611 and 231478 (8799 Festival St, 2018 filing): completions 2018-07-05 and 2018-06-29, project number 19949: one house
        cleaned, _ = run("chino_solaire_festival")
        self.assertEqual(counted(cleaned, "completion", address="8799 FESTIVAL"), 1)


class JGroupTests(unittest.TestCase):
    """F1 row 13 (C6-23): a J1 group never holds two projects, and a chain through a record without the stage still joins."""

    def test_anaheim_255_n_anaheim_blvd_220_and_11_stay_separate(self):
        # 843405 (Uptown Village, 2019 filing, completion 2019-05-17, 220) and 61886 (Alexan, 2022 filing, completion 2021-08-19, 11)
        cleaned, _ = run("anaheim255")
        self.assertEqual(counted(cleaned, "completion", "2019-05-17"), 220)
        self.assertEqual(counted(cleaned, "completion", "2021-08-19"), 11)

    def test_walnut_528_green_river_rd_permit_counts_once(self):
        # 745687 (2025 filing) holds permit 2022-10-31, count 1, and completion 2024-03-04 with 601897 (a hand decision merges them)
        cleaned, _ = run("walnut528")
        self.assertEqual(counted(cleaned, "permit", "2022-10-31"), 1)
        self.assertEqual(counted(cleaned, "completion", "2024-03-04"), 1)


class CountFromTests(unittest.TestCase):
    """F1b `count_from` entries (C6-18) and the other per-case count settlements."""

    def test_sonoma_655_w_spain_st_permits_30(self):
        # 2020 filing: buildings 1-4 at 5, 5, 10, 10 (310788, 332537, 327915, 310789), permit 2019-08-06; the 2019 filing holds 1 per
        # building and the 2021 filing 6, 6, 12, 12
        cleaned, _ = run("sonoma")
        self.assertEqual(counted(cleaned, "permit", "2019-08-06"), 30)
        by_building = sorted(int(c) for c in cleaned.loc[cleaned["BP_ISSUE_DT1"].astype("string").eq("2019-08-06"), "NO_BUILDING_PERMITS"])
        self.assertEqual(by_building, [5, 5, 10, 10])

    def test_la_200_e_washington_blvd_permits_105(self):
        # 248551 (2020 filing, permit 2020-11-25, 42) against 899002 (2024 filing, same permit, 105, completion 105)
        cleaned, typos = run("la_wash")
        self.assertEqual(counted(cleaned, "permit", "2020-11-25"), 105)
        self.assertEqual(len(logged(typos, "conflicting_count", "permit", "42")), 1)

    def test_la_6263_n_topanga_canyon_blvd_permits_343_and_686_logged(self):
        # 873637 (2018 filing, permit 2018-10-17, 343) against 166394 (2021 filing, 686 under two permits)
        cleaned, typos = run("topanga")
        self.assertEqual(counted(cleaned, "permit", "2018-10-17"), 343)
        self.assertEqual(len(logged(typos, "conflicting_count", "permit", "686")), 1)

    def test_los_gatos_258_union_ave_permit_3_completion_4(self):
        # 93731 (2020 filing, permit 2020-06-16, 3) against 293144 (2022 filing, permit 4, completion 2022-01-10, 4)
        cleaned, typos = run("lg_union")
        self.assertEqual(counted(cleaned, "permit", "2020-06-16"), 3)
        self.assertEqual(counted(cleaned, "completion", "2022-01-10"), 4)
        self.assertEqual(len(logged(typos, "conflicting_count", "permit", "4")), 1)

    def test_ventura_947_schooner_way_permits_300(self):
        # 276597 (2018 filing, permit 2018-04-24, 300); the 2020-2022 filings enter 270
        cleaned, _ = run("ventura")
        self.assertEqual(counted(cleaned, "permit", "2018-04-24"), 300)

    @unittest.expectedFailure  # R7 never links rows of one filing; C6-6 keeps C6-18 from comparing a count-2 row with a count-1 row
    def test_fullerton_604_w_amerige_ave_a_permit_1(self):
        # 492246 (2020 filing, permit 2020-09-09, 1) against 575435 and 683526 (2024 and 2025 filings, 2): one ADU, one permit
        cleaned, _ = run("fullerton")
        self.assertEqual(counted(cleaned, "permit", "2020-09-09"), 1)

    @unittest.expectedFailure  # R7 applies across filings only; both rows are in the 2023 filing
    def test_la_1535_n_gordon_st_permit_10(self):
        # 634390 (ADU row, 1) and 900986 (5+ row, 10), 2023 filing, permit 2023-11-01: the 10 includes the 1
        cleaned, _ = run("gordon")
        self.assertEqual(counted(cleaned, "permit", "2023-11-01"), 10)

    @unittest.expectedFailure  # identity reads 300917 (2022) and 329588 (2023) UNRELATED: one stage, two dates
    def test_los_gatos_17621_high_st_three_entitlements(self):
        # detached ADU D-22-011 (300917, 329588, 554445, 705396 and the idless 167812), JADU D21-021 (544651, 703170) and
        # SFD TUD22-002 (322202, 544652, 699179): three homes, one entitlement each
        cleaned, _ = run("lg_high")
        self.assertEqual(counted(cleaned, "entitlement"), 3)

    def test_richmond_1800_esmond_ave_permits_2(self):
        # B22-02886 (unit 2) and B23-01221 (unit A), both 2024-05-23, in the 2024 and 2025 filings
        cleaned, _ = run("richmond")
        self.assertEqual(counted(cleaned, "permit", "2024-05-23"), 2)

    def test_mariposa_3388_triangle_rd_permits_2_completions_2(self):
        # `3388 Triangle Rd.` and `3388 3388A Triangle Rd.`, tracking 35638, permit 2021-01-13, completion 2021-04-28, in four filings
        cleaned, _ = run("mariposa")
        self.assertEqual(counted(cleaned, "permit", "2021-01-13"), 2)
        self.assertEqual(counted(cleaned, "completion", "2021-04-28"), 2)

    @unittest.expectedFailure  # R-2 merges the two `7150 Indigo` rows (one filing, only the permit date differs); no entry or rule names them two homes
    def test_buena_park_7150_indigo_permits_2(self):
        # 294583 (permit 2020-06-18) and 309815 (2020-07-20), 2020 filing, project number DA18-30018; 105089 (2021 filing,
        # B-18-32058, permit 2020-06-16) is the first home again
        cleaned, _ = run("buena_indigo")
        self.assertEqual(counted(cleaned, "permit", address="^7150 INDIGO"), 2)

    @unittest.expectedFailure  # two ADU rows of one filing differ in two stage dates, which R-2 does not merge
    def test_artesia_11840_166th_st_one_at_each_stage(self):
        # 657070 and 675322, 2025 filing, tracking A-2346: entitlements 2025-04-14 and 2024-08-26, permits 2025-04-07 and 2025-12-12,
        # one completion 2025-12-12
        cleaned, _ = run("artesia")
        self.assertEqual([counted(cleaned, s) for s in ("entitlement", "permit", "completion")], [1, 1, 1])

    def test_san_bernardino_curtis_ln_unit_2_permits_6(self):
        # five identical ADU rows (permit 2021-11-12: 61607, 61608, 61609, 62949, 819208) and 60979 (2021-11-17), APN TR17329080000
        cleaned, _ = run("curtis")
        self.assertEqual(counted(cleaned, "permit", unit_cat="ADU"), 6)


class OverlapAndTypoTests(unittest.TestCase):
    """F1 rows 9 and 10 and F0 C6-14, at the count the pairs decide."""

    def test_oxnard_304_w_birch_st_two_entitlements(self):
        # tracking 22-131-204 and 22-131-203: two ADUs, each entitled 2022-10-05 (275175, 296882 in the 2022 filing)
        cleaned, _ = run("oxnard")
        self.assertEqual(counted(cleaned, "entitlement", "2022-10-05"), 2)

    def test_contra_costa_2072_alameda_diablo_one_entitlement(self):
        # 35403 (CDSU22-00119) and 540584 (CDSU22-0011): entitlement 2022-11-14, 1 on each
        cleaned, _ = run("contra_costa")
        self.assertEqual(counted(cleaned, "entitlement", "2022-11-14"), 1)

    def test_los_gatos_407_university_ave_one_entitlement(self):
        # 530047 (D-23-005) and 678972 (D-24-005): entitlement 2024-05-24, 1 on each
        cleaned, _ = run("lg_university")
        self.assertEqual(counted(cleaned, "entitlement", "2024-05-24"), 1)

    def test_pleasant_hill_30_paradise_ln_one_entitlement(self):
        # 61166 (20211486) and 470894 (20211483): entitlement 2021-11-18, 1 on each
        cleaned, _ = run("pleasant_hill")
        self.assertEqual(counted(cleaned, "entitlement", "2021-11-18"), 1)

    def test_modesto_2307_oakdale_rd_two_permits(self):
        # 13390 (BLD2022-01946, space #103) and 502691 (BLD2022-01949, space #67): permit 2022-05-24, two homes
        cleaned, _ = run("modesto")
        self.assertEqual(counted(cleaned, "permit", "2022-05-24"), 2)


class HandDecisionTests(unittest.TestCase):
    """The hand decisions of `disambiguation_cases.json` at the count they decide."""

    def test_la_829_e_81st_st_and_829_half_one_permit(self):
        # 665004 (829, 2022 filing) and 603932 (829 1/2, 2023 filing): permit 2022-11-15, 1 on each
        cleaned, _ = run("la_81st")
        self.assertEqual(counted(cleaned, "permit", "2022-11-15"), 1)

    def test_anaheim_801_half_n_sabina_st_one_entitlement_and_one_permit(self):
        # 882472 (801 1/2 N Sabina St #B, 2021 filing) and 61393 (801 N Sabina St B, 2022 filing): 2021-10-26, 1 on each
        cleaned, _ = run("anaheim_sabina")
        self.assertEqual(counted(cleaned, "entitlement", "2021-10-26"), 1)
        self.assertEqual(counted(cleaned, "permit", "2021-10-26"), 1)

    def test_la_7634_de_soto_ave_one_permit(self):
        # 165968 (7634 S, 2021 filing) and 906431 (7634 N, 2022 filing): permit 2021-07-08, 1 on each
        cleaned, _ = run("la_desoto")
        self.assertEqual(counted(cleaned, "permit", "2021-07-08"), 1)

    def test_inyo_county_226_canyon_dr_completion_counts_2023_06_16(self):
        # 314866 (2023 filing, completion 2023-06-16) and 676182 (2025 filing, 2025-07-17): one event, two in-year dates
        cleaned, typos = run("inyo")
        self.assertEqual(counted(cleaned, "completion", "2023-06-16"), 1)
        self.assertEqual(counted(cleaned, "completion", "2025-07-17"), 0)

    def test_inyo_county_226_canyon_dr_copy_date_is_logged(self):
        _, typos = run("inyo")
        self.assertEqual(len(logged(typos, "duplicate_entry_conflict", "completion", "2025-07-17")), 1)

    def test_encinitas_1058_normandy_hill_entitlement_counts_2024_09_26(self):
        # 545853 (2024 filing, entitlement 2024-09-26) and 726390 (2025 filing, 2025-09-26)
        cleaned, _ = run("encinitas")
        self.assertEqual(counted(cleaned, "entitlement", "2024-09-26"), 1)
        self.assertEqual(counted(cleaned, "entitlement", "2025-09-26"), 0)

    def test_la_sabila_85_permits(self):
        # 85 rows of the 2024 filing, count 1, permit 2024-09-27, at 2357 santa fe ave, vista (each row is one residence)
        cleaned, _ = run("la_sabila")
        self.assertEqual(counted(cleaned, "permit", "2024-09-27"), 85)

    def test_la_sabila_85_completions(self):
        # 85 rows of the 2025 filing, count 1, completion 2025-12-17
        cleaned, _ = run("la_sabila")
        self.assertEqual(counted(cleaned, "completion", "2025-12-17"), 85)

    def test_walnut_465_wrangler_way_permit_counts_2024_02_28(self):
        # 580361 (2024 filing, permit 2024-02-28) and 739252 (2025 filing, permit typed 2029-02-28): one ADU
        cleaned, typos = run("walnut_wrangler")
        self.assertEqual(counted(cleaned, "permit", "2024-02-28"), 1)
        self.assertEqual(counted(cleaned, "permit", "2029-02-28"), 0)
        self.assertEqual(len(logged(typos, "duplicate_entry_conflict", "permit", "2029-02-28")), 1)

    def test_walnut_465_wrangler_way_completion_counts_2024_11_14(self):
        # 580361 (completion 2024-11-14) and 739252 (completion 2025-11-14)
        cleaned, typos = run("walnut_wrangler")
        self.assertEqual(counted(cleaned, "completion", "2024-11-14"), 1)
        self.assertEqual(counted(cleaned, "completion", "2025-11-14"), 0)
        self.assertEqual(len(logged(typos, "duplicate_entry_conflict", "completion", "2025-11-14")), 1)

    def test_canyon_lake_23057_gray_fox_permit_counts_2018_06_14_and_completion_2020_02_24(self):
        # 371298 (2018 filing, permit 2018-06-14) and 314379 (2020 filing, permit typed 2029-02-24, completion 2020-02-24)
        cleaned, typos = run("canyon_lake")
        self.assertEqual(counted(cleaned, "permit", "2018-06-14"), 1)
        self.assertEqual(counted(cleaned, "permit", "2029-02-24"), 0)
        self.assertEqual(counted(cleaned, "completion", "2020-02-24"), 1)
        self.assertEqual(len(logged(typos, "duplicate_entry_conflict", "permit", "2029-02-24")), 1)


class LimitAndEntryTests(unittest.TestCase):
    """The C6-21 limit and the `count_from` data check, on records changed only where the test says."""

    def test_c6_21_two_placeholder_address_rows_of_one_permit_are_two_homes(self):
        # Chino 90612's shape (2020 filing, `999999 SEE DESCRIPTION`, count 1, permit 2019-10-17) twice, differing in NOTES, given one real
        # permit id: SAME by permit, same filing, same off-year value. The placeholder address does not qualify them as copies
        # (C6-21), so both count; the same pair at `16117 LINDEN LN` is one home counted once.
        base = {c: RECORDS["90612"].get(c, "") for c in COLUMNS}
        base.update(JURS_TRACKING_ID="B19-0001", PROJECT_NAME="", APN="", CO_ISSUE_DT1="", NO_OTHER_FORMS_OF_READINESS="0")

        def permits(address):
            frame = pd.DataFrame([{**base, "STREET_ADDRESS": address, "NOTES": note} for note in ("a", "b")], dtype="string")
            path = case_file([], frame)
            try:
                cleaned, _ = engine.apply_stage_rules(frame.copy(), disambiguation=path)
            finally:
                os.unlink(path)
            return counted(cleaned, "permit", "2019-10-17")

        self.assertEqual(permits("999999 SEE DESCRIPTION"), 2)
        self.assertEqual(permits("16117 LINDEN LN"), 1)

    def test_a_count_from_counted_record_with_no_date_raises(self):
        # Inyo 314866 with its completion date blanked, and the entry's counted side blanked to match: the matched record holds
        # no dated completion cell, so the entry no longer describes the data
        srcs, frame = frame_of("inyo")
        frame.loc[0, "CO_ISSUE_DT1"] = ""
        entry = next(e for e in SHIPPED if e["verdict"] == "count_from" and e["counted"]["src"] == 314866)
        counted_side = {**entry["counted"], "stage_date": "", "src": 1}
        copy_side = {**entry["copies"][0], "src": 2}
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump([{**entry, "counted": counted_side, "copies": [copy_side]}], handle)
        handle.close()
        try:
            with self.assertRaisesRegex(ValueError, "no dated completion cell"):
                engine.apply_stage_rules(frame.copy(), disambiguation=handle.name)
        finally:
            os.unlink(handle.name)


if __name__ == "__main__":
    unittest.main()
