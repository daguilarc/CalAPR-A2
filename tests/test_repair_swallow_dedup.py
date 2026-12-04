"""Repair of swallowed records, split/shifted/over-wide rows and the dedup key.

Needs `tablea2_old_52col.csv` (gitignored old export, sha256 pinned in test_vectorized_repair) at the repo
root; a missing file fails the module, it is never skipped.
"""
import contextlib
import csv
import hashlib
import io
import itertools
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "data-cleanup/tablea2_parsefilter_repair.py"
import importlib.util

spec = importlib.util.spec_from_file_location("swallow_cleaner", SOURCE)
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)

OLD_EXPORT_PATH = REPO / "tablea2_old_52col.csv"
RAW_PATH = OLD_EXPORT_PATH
with open(RAW_PATH, encoding="utf-8", newline="") as _fh:
    HEADER = next(csv.reader(_fh))
W = len(HEADER)


def row(**over):
    """A 52-field row from the real header; unspecified fields are ''."""
    unknown = set(over) - set(HEADER)
    assert not unknown, unknown
    return [over.get(c, "") for c in HEADER]


def to_text(rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(HEADER)
    for r in rows:
        writer.writerow(r)
    return buf.getvalue()


def frame_of(rows):
    return pd.DataFrame(rows, columns=HEADER)


class DedupCoercionTests(unittest.TestCase):
    def test_output_values_preserved(self):
        active = dict(BP_ISSUE_DT1="2023-03-04", NO_BUILDING_PERMITS="1", BP_ABOVE_MOD_INCOME="1")
        rows = [
            valid_layout_row(APN="A", DEM_DES_UNITS="N", NO_ENTITLEMENTS="", **active),
            valid_layout_row(APN="B", DEM_DES_UNITS="2", **active),
        ]
        out, (verification, _) = cleaner.apply_stage_rules(frame_of(rows))
        self.assertEqual(verification, [])
        self.assertEqual(list(out["DEM_DES_UNITS"]), ["N", "2"])
        self.assertEqual(out["NO_ENTITLEMENTS"].iloc[0], "")


class DedupKeyTests(unittest.TestCase):
    BASE = dict(JURIS_NAME="T", CNTY_NAME="Alameda", YEAR="2023", APN="A", STREET_ADDRESS="1 X", PROJECT_NAME="P",
                JURS_TRACKING_ID="T1", UNIT_CAT="SFD", TENURE="Owner", CO_ISSUE_DT1="2023-01-01",
                NO_OTHER_FORMS_OF_READINESS="1", CO_ABOVE_MOD_INCOME="1")

    def pair(self, a, b):
        return frame_of([row(**{**self.BASE, **a}), row(**{**self.BASE, **b})])

    def test_pairs_reported(self):
        out, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {"CO_ISSUE_DT1": "2023-02-02"}))
        self.assertEqual(list(out["CO_ISSUE_DT1"]), ["2023-01-01"])
        self.assertEqual([(r["src"], r["related_src"], r["stage_date"], r["stage_count"])
                          for r in changes if r["action"] == "row_deduplicated"], [(2, 1, "2023-02-02", "1")])

    def test_pairs_name_their_kind(self):
        _, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {"CO_ISSUE_DT1": "2023-02-02"}))
        self.assertEqual([r["rule"] for r in changes], ["same_filing_one_date"])

    def test_blank_id_removal_listed(self):
        out, (changes, typos) = cleaner.apply_stage_rules(self.pair({"JURS_TRACKING_ID": ""}, {}))
        self.assertEqual(list(out["JURS_TRACKING_ID"]), ["T1"])
        self.assertEqual([(r["rule"], r["JURS_TRACKING_ID"], r["related_src"]) for r in changes],
                         [("blank_id_copy", "", 2)])
        self.assertEqual([(r["kind"], r["value_as_entered"], r["source"]) for r in typos],
                         [("blank_id_copy", "", 1)])

    def test_missing_values_shown_blank_not_nul(self):
        missing = {"APN": pd.NA, "PROJECT_NAME": pd.NA}
        out, (changes, typos) = cleaner.apply_stage_rules(self.pair(missing, missing))
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            log = root / "verify.csv"
            engine = cleaner
            engine.write_outputs(engine.MaterializedOutput(out, changes, typos), root / "out", verify_log=log)
            raw = log.read_text(encoding="utf-8")
            with log.open(encoding="utf-8", newline="") as stream:
                (record,) = csv.DictReader(stream)
        self.assertEqual((record["APN"], record["PROJECT_NAME"]), ("", ""))
        self.assertNotIn(chr(0), raw)

    def test_identical_pair_not_reported(self):
        """The replacement audit records an identical pair explicitly."""
        out, (changes, _) = cleaner.apply_stage_rules(self.pair({}, {}))
        self.assertEqual(len(out), 1)
        self.assertEqual([(r["action"], r["rule"], r["src"], r["related_src"]) for r in changes],
                         [("row_deduplicated", "identical_row", 2, 1)])


class MalformedApnCopyDedupTests(unittest.TestCase):
    BAD_APN = "22197"
    GOOD_APN = "460-410-004"
    HEADER69 = pd.read_csv(REPO / "tablea2.csv", nrows=0).columns.tolist()

    def wide_row(self, **over):
        values = dict(JURIS_NAME="HEMET", CNTY_NAME="Riverside", YEAR="2025", APN=self.BAD_APN,
                      PRIOR_APN=self.BAD_APN, STREET_ADDRESS="5343 AMARYLLIS ST.", PROJECT_NAME="B2404-095",
                      JURS_TRACKING_ID="SFR", UNIT_CAT="SFD", TENURE="Owner",
                      NO_BUILDING_PERMITS="1", BP_ISSUE_DT1="2025-04-02", BP_ABOVE_MOD_INCOME="1")
        values.update(over)
        return [values.get(column, "") for column in self.HEADER69]

    def pair(self, bad=None, good=None):
        malformed = {"PRIOR_APN": self.BAD_APN, **(bad or {})}
        canonical = {"APN": self.GOOD_APN, "PRIOR_APN": self.GOOD_APN, **(good or {})}
        return pd.DataFrame([self.wide_row(**malformed), self.wide_row(**canonical)], columns=self.HEADER69)

    def test_exact_69_column_pair_drops_only_malformed_copy(self):
        """Failure caught: Diego can publish the same Hemet permit twice when its malformed APN copy is not collapsed; the reviewer loses the literal values if the removal is unreported."""
        frame = self.pair()
        result, (changes, typos) = cleaner.apply_stage_rules(frame.copy())
        self.assertEqual(len(frame.columns), 69)
        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0][["APN", "PRIOR_APN"]].tolist(), [self.GOOD_APN, self.GOOD_APN])
        self.assertEqual([(r["rule"], r["APN"], r["related_src"]) for r in changes],
                         [("malformed_apn_copy", self.BAD_APN, 2)])
        self.assertEqual([(r["kind"], r["value_as_entered"]) for r in typos],
                         [("malformed_apn_copy", self.BAD_APN)])

    def test_nonunique_or_unqualified_pairs_are_not_malformed_apn_collapses(self):
        """Failure caught: an unsupported APN inference removes a different permit; Diego receives an incorrect cleaned row and the reviewer sees a false justification."""
        cases = [
            ("year differs", self.pair(good={"YEAR": "2024"})),
            ("project differs", self.pair(good={"PROJECT_NAME": "B2404-096"})),
            ("blank address", self.pair(bad={"STREET_ADDRESS": ""})),
            ("unrecognized malformed literal", self.pair(bad={"APN": "1960-10-06", "PRIOR_APN": "1960-10-06"})),
            ("noncanonical good APN", self.pair(good={"APN": "460-410-004-X", "PRIOR_APN": "460-410-004-X"})),
            ("missing malformed prior APN", self.pair(bad={"PRIOR_APN": pd.NA})),
            ("missing canonical prior APN", self.pair(good={"PRIOR_APN": pd.NA})),
        ]
        duplicate_good = self.pair()
        duplicate_good = pd.concat([duplicate_good, duplicate_good.iloc[[1]]], ignore_index=True)
        duplicate_bad = self.pair()
        duplicate_bad = pd.concat([duplicate_bad, duplicate_bad.iloc[[0]]], ignore_index=True)
        cases.extend([("duplicate canonical", duplicate_good), ("duplicate malformed", duplicate_bad)])
        for label, frame in cases:
            with self.subTest(label=label):
                _, (changes, typos) = cleaner.apply_stage_rules(frame)
                self.assertNotIn("malformed_apn_copy", [item["rule"] for item in changes])
                self.assertNotIn("malformed_apn_copy", [item["kind"] for item in typos])

    def test_52_column_frame_is_outside_the_gate(self):
        base = dict(JURIS_NAME="HEMET", CNTY_NAME="Riverside", YEAR="2025", BP_ISSUE_DT1="2025-04-02",
                    NO_BUILDING_PERMITS="1", BP_ABOVE_MOD_INCOME="1")
        frame = frame_of([row(**base, APN=self.BAD_APN), row(**base, APN=self.GOOD_APN)])
        result, (changes, _) = cleaner.apply_stage_rules(frame)
        self.assertEqual(list(result["APN"]), [self.BAD_APN, self.GOOD_APN])
        self.assertEqual(changes, [])


def raw_line(**over):
    """A 52-field raw line, joined with bare commas (values are written as given)."""
    return ",".join(row(**over))


class HostCloserTests(unittest.TestCase):
    HEADER_LINE = ",".join(HEADER)

    def host_text(self):
        host = ("HOSTJ,Cnty,2023" + "," * 39
                + r',"Used HCD Affordability Calculator to determine affordability level\\"",""'
                + ',0,0,0,0,0,"","",""')
        nextj = 'NEXTJ""",Cnty,2023,,P2,A2,,T2,SFD,Owner'
        thirdj = "THIRDJ,Cnty,2023" + "," * 49
        return "\n".join([self.HEADER_LINE, host, nextj, thirdj]) + "\n"

    def test_host_and_truncated_separate(self):
        """§10.1 failure caught: the asserted behavior “host and truncated separate” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        result = repair_text(self.host_text())
        records = list(csv.reader(io.StringIO(result[0])))[1:]
        self.assertEqual([len(r) for r in records], [52, 10, 52])
        host = records[0]
        self.assertEqual(host[HEADER.index("NO_FA_DR")],
                         'Used HCD Affordability Calculator to determine affordability level"')
        self.assertEqual(host[HEADER.index("TERM_AFF_DR"):HEADER.index("NOTES") + 1],
                         ['', '0', '0', '0', '0', '0', '', '', ''])
        self.assertEqual(records[1][0], "NEXTJ")
        self.assertEqual(result[4], 1)

    def test_no_closer_no_change(self):
        """§10.1 failure caught: the asserted behavior “no closer no change” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        text = "\n".join([self.HEADER_LINE,
                          "HOSTJ,Cnty,2023" + "," * 39 + r',"text\\"",""' + ",0" * 8,
                          raw_line(JURIS_NAME="OTHER", CNTY_NAME="Alameda", YEAR="2023")]) + "\n"
        result = repair_text(text)
        self.assertEqual(result[0], text)
        self.assertEqual(result[4], 0)

    def test_opener_followed_by_space_unchanged(self):
        """§10.1 failure caught: the asserted behavior “opener followed by space unchanged” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        text = self.HEADER_LINE + "\n" + 'A,B,' + r'"\\"" x' + ",C\n"
        result = repair_text(text)
        self.assertEqual(result[0], text)
        self.assertEqual(result[1], 0)

    def test_opener_quote_by_column(self):
        """§10.1 failure caught: the asserted behavior “opener quote by column” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        opener = r'"\\""'
        text = "\n".join([
            self.HEADER_LINE,
            raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NO_FA_DR=opener),
            raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", PRIOR_APN=opener)]) + "\n"
        result = repair_text(text)
        df, rejects, reconstructed, counts = load_path(result[0], result[5])
        self.assertEqual(df["NO_FA_DR"].iloc[0], '"')
        self.assertTrue(pd.isna(df["PRIOR_APN"].iloc[1]))
        self.assertEqual(counts["opener_quote_cells_kept"], 1)
        self.assertEqual(counts["opener_quote_cells_emptied"], 1)


def repair_text(text):
    """`_repair_stream` of `text` through temp files, as the old whole-text repair's 6-tuple
    (repaired text, n_openers, n_closers, closer_lines, host_closer_repairs, opener_lines)."""
    with tempfile.TemporaryDirectory() as directory:
        raw, out = Path(directory) / "raw.csv", Path(directory) / "repaired.csv"
        raw.write_text(text, encoding="utf-8", newline="")
        openers, closers, closer_lines, hosts, opener_lines, _, fired = cleaner._repair_stream(raw, out)
        repaired = out.read_text(encoding="utf-8", newline="") if fired else text.replace("\r\n", "\n").replace("\r", "\n")
        return repaired, openers, closers, closer_lines, hosts, opener_lines


def cell(df, i, col):
    """A cell as text, '' for a missing value."""
    v = df[col].iloc[i]
    return "" if pd.isna(v) else str(v)


as_text = lambda f: f.astype(object).where(f.notna(), "").astype(str)

_RAW_LINES = {}


def raw_file_line(n):
    """Raw line n (1-based) of the old export, streamed; only the requested lines are kept.

    Reads with universal newlines, as `read_text(...).splitlines()` did (the file holds no other
    separator, checked by `test_streamed_line_equals_splitlines`). Holding every line of the file
    cost 1.1 GB in the suite process for the rest of the run.
    """
    if n not in _RAW_LINES:
        with open(RAW_PATH, encoding="utf-8", errors="replace") as fh:
            _RAW_LINES[n] = next(itertools.islice(fh, n - 1, None)).rstrip("\n")
    return _RAW_LINES[n]


def load_path(text, openers=frozenset()):
    """`_load_repaired_records` of `text`, which it reads from a temp file (the loader takes paths only)."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "records.csv"
        path.write_text(text, encoding="utf-8", newline="")
        return cleaner._load_repaired_records(path, set(openers))


load = load_path


HEADER_LINE = ",".join(HEADER)


class OverwideTests(unittest.TestCase):
    def test_null_excess_trimmed_other_reported(self):
        base = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner",
                    BP_ISSUE_DT1="2023-05-09", NO_BUILDING_PERMITS="1", BP_ABOVE_MOD_INCOME="1")
        x = row(APN='016709102"""', **base) + ["NULL"]
        y = row(APN="P2", **base) + ["X"]
        metrics = []

        def read(root, name):
            with (root / name).open(encoding="utf-8", newline="") as stream:
                return list(csv.DictReader(stream))

        def check(records):
            counters = dict(metrics)
            expected = counters["overwide_rows_trimmed"] + counters["overwide_rows_unrepaired"]
            self.assertEqual(len(records), expected)
            self.assertEqual([(r["rule"], r["src"], r["APN"]) for r in records],
                             [("overwide_trim", "1", "016709102"), ("overwide_unrepaired", "", "P2")])
            self.assertIn("columns_rebuilt=APN", records[0]["note"])
            self.assertIn("line=3", records[1]["note"])

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            root = Path(directory)
            (root / "tablea2.csv").write_text(to_text([x, y]), encoding="utf-8")
            stack.enter_context(patch.object(cleaner, "_print_summary_block", side_effect=lambda rows: metrics.extend(rows)))
            with contextlib.redirect_stdout(io.StringIO()):
                cleaner.run_repair(root, root, verify_log=root / "verify.csv")
            cleaned = read(root, "tablea2_cleaned_parsefilter_repair.csv")
            verification = read(root, "verify.csv")
        self.assertEqual([r["APN"] for r in cleaned], ["016709102"])
        check(verification)
        with self.assertRaises(AssertionError):
            check(verification[1:])


class ContinuationTests(unittest.TestCase):
    PARENT = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NOTES="first part")

    def test_notes_fold(self):
        """§10.1 failure caught: the asserted behavior “notes fold” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, _, counts = load(to_text([row(**self.PARENT), ["second", 'part"'] + ["NULL"] * 50]))
        self.assertEqual(len(df), 1)
        self.assertEqual(cell(df, 0, "NOTES"), "first part\nsecond,part")
        self.assertEqual(counts["fold_terminator_quotes_stripped"], 1)

    def test_split_rejoin(self):
        """§10.1 failure caught: the asserted behavior “split rejoin” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        parent = ["TOWN", "San Diego", "2018", "", "P", "A", "GENESIS"] + ["NULL"] * 45
        tail = (['MILLENIA"', "T9", "2 to 4", "Owner"] + ["0"] * 7 + ["", "0"] + ["0"] * 7 + ["2018-03-27", "3"]
                + ["0"] * 7 + ["2019-01-25", "3"] + ["0"] * 15 + ["NULL"] * 6)
        df, _, _, counts = load(to_text([parent, tail]))
        self.assertEqual(len(df), 1)
        self.assertEqual(cell(df, 0, "PROJECT_NAME"), 'GENESIS\nMILLENIA"')
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), "T9")
        self.assertEqual(cell(df, 0, "UNIT_CAT"), "2 to 4")
        self.assertEqual(cell(df, 0, "TENURE"), "Owner")
        self.assertEqual(cell(df, 0, "BP_ISSUE_DT1"), "2018-03-27")

    def test_guard_blocks_across_other_record(self):
        """§10.1 failure caught: the asserted behavior “guard blocks across other record” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, _, counts = load(to_text([row(**self.PARENT), ["OTHERJ"], ["second", 'part"'] + ["NULL"] * 50]))
        self.assertEqual(counts["continuation_rows_unresolved"], 1)
        self.assertEqual(counts["notes_continuation_rows"], 0)
        self.assertEqual(cell(df, 0, "NOTES"), "first part")

    def test_no_parent(self):
        """§10.1 failure caught: the asserted behavior “no parent” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, _, counts = load(to_text([["second", 'part"'] + ["NULL"] * 50, row(**self.PARENT)]))
        self.assertEqual(counts["continuation_rows_unresolved"], 1)
        self.assertEqual(len(df), 2)


class SonomaMemoTests(unittest.TestCase):
    MEMO = ('Applied ABAG methodology from Technical Memo \\Using ADUs to Satisfy RHNA\\\\" of 30% VL')

    def memo_row(self, **over):
        return row(JURIS_NAME="SONOMA COUNTY", CNTY_NAME="Sonoma", YEAR="2023", UNIT_CAT="ADU", TENURE="Renter",
                   NO_FA_DR=self.MEMO, TERM_AFF_DR="30% Low", DEM_DES_UNITS="30% Mod", DEM_OR_DES_UNITS='10% AM."',
                   DEM_DES_UNITS_OWN_RENT="", DENSITY_BONUS_TOTAL="1", DENSITY_BONUS_NUMBER_OTHER_INCENTIVES="0",
                   DENSITY_BONUS_INCENTIVES="0", DENSITY_BONUS_RECEIVE_REDUCTION="0", NOTES="0", **over)

    def test_realign(self):
        """§10.1 failure caught: the asserted behavior “realign” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, _, counts = load(to_text([self.memo_row()]))
        self.assertEqual(cell(df, 0, "NO_FA_DR"),
                         'Applied ABAG methodology from Technical Memo \\Using ADUs to Satisfy RHNA\\\\" of 30% VL,30% Low,30% Mod,10% AM.')
        self.assertEqual([cell(df, 0, c) for c in ("TERM_AFF_DR", "DEM_DES_UNITS", "DEM_OR_DES_UNITS",
                                                    "DEM_DES_UNITS_OWN_RENT", "DENSITY_BONUS_TOTAL",
                                                    "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES")],
                         ["", "1", "0", "0", "0", "0"])
        self.assertEqual([cell(df, 0, c) for c in ("DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION", "NOTES")],
                         ["", "", ""])
        self.assertEqual(counts["sonoma_memo_rows_realigned"], 1)


def valid_layout_row(**over):
    base = dict(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner")
    base.update(over)
    return row(**base)


class ShiftedRowTests(unittest.TestCase):
    def real(self, n):
        df, _, _, counts = load(HEADER_LINE + "\n" + raw_file_line(n) + "\n")
        self.assertEqual(len(df), 1)
        self.assertEqual(df.shape[1], W)
        return df, counts

    def test_merge(self):
        """§10.1 failure caught: the asserted behavior “merge” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counts = self.real(357383)
        self.assertEqual(cell(df, 0, "PROJECT_NAME"), 'NEW SFR AT \\TRELLIS\\\\" [LOT 3,BLDG 7,PLAN 2-A] UNIT 7')
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), "B161664")
        self.assertEqual(cell(df, 0, "UNIT_CAT"), "SFD")
        self.assertEqual(cell(df, 0, "TENURE"), "Owner")
        self.assertEqual([cell(df, 0, c) for c in HEADER[-2:]], ["", ""])
        self.assertEqual(counts["shifted_rows_realigned_merge"], 1)

    def test_merge_next(self):
        """§10.1 failure caught: the asserted behavior “merge next” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counts = self.real(136226)
        self.assertEqual(cell(df, 0, "PROJECT_NAME"), 'BLDG 1:  PLAN TYPE \\ B \\\\" 2,256 SF.  4  BEDROOMS')
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), "BLDG22-2630")
        self.assertEqual(cell(df, 0, "UNIT_CAT"), "SFD")
        self.assertEqual(cell(df, 0, "TENURE"), "Owner")
        self.assertEqual(cell(df, 0, "ENT_APPROVE_DT1"), "2022-12-21")
        self.assertEqual(cell(df, 0, "NO_ENTITLEMENTS"), "1")
        self.assertEqual(counts["shifted_rows_realigned_merge_next"], 1)

    def test_unmerge_project(self):
        """§10.1 failure caught: the asserted behavior “unmerge project” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counts = self.real(623464)
        self.assertEqual(cell(df, 0, "PROJECT_NAME"), "NATOMAS MEADOWS-ALLEY LOAD")
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), "RES-1824393")
        self.assertEqual(df.shape[1], 52)
        self.assertEqual(counts["shifted_rows_realigned_unmerge"], 1)

    def test_unmerge_tracking(self):
        """§10.1 failure caught: the asserted behavior “unmerge tracking” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counts = self.real(788105)
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), "ADU-01832-2020")
        self.assertEqual(cell(df, 0, "UNIT_CAT"), "ADU")
        self.assertEqual(counts["shifted_rows_realigned_unmerge"], 1)

    def test_ambiguous_left(self):
        """§10.1 failure caught: the asserted behavior “ambiguous left” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        intended = valid_layout_row(
            STREET_ADDRESS='1 \\A\\\\" ST', PROJECT_NAME='X \\B\\\\" Y"', JURS_TRACKING_ID="T1",
            **{c: "0" for c in cleaner._layout_count_cols(HEADER)})
        first, last = HEADER.index("JURS_TRACKING_ID"), HEADER.index("DENSITY_BONUS_RECEIVE_REDUCTION")
        shifted = list(intended)
        shifted[first + 1:last + 2] = intended[first:last + 1]
        shifted[first] = 'Z"'
        stage = cleaner._RecordStage(HEADER)
        valid = {tuple(new) for _, new, _ in cleaner._shift_candidates(shifted, stage) if stage.layout_valid(new)}
        self.assertEqual(len(valid), 2)
        df, _, _, counts = load(to_text([shifted]))
        self.assertEqual(counts["shifted_rows_unresolved"], 1)
        self.assertEqual(cell(df, 0, "PROJECT_NAME"), shifted[HEADER.index("PROJECT_NAME")])
        self.assertEqual(cell(df, 0, "JURS_TRACKING_ID"), 'Z"')
        self.assertEqual(cell(df, 0, "UNIT_CAT"), "T1")

    def test_valid_and_sonoma_non_memo_unchanged(self):
        """§10.1 failure caught: the asserted behavior “valid and sonoma non memo unchanged” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        sonoma = row(JURIS_NAME="SONOMA COUNTY", CNTY_NAME="Sonoma", YEAR="2023", UNIT_CAT="ADU", TENURE="Renter",
                     NO_FA_DR="Some other text", TERM_AFF_DR="30% Low", DEM_DES_UNITS="30% Mod", DEM_OR_DES_UNITS="x")
        rows = [valid_layout_row(APN="A", NOTES="n"), sonoma]
        df, _, _, counts = load(to_text(rows))
        self.assertEqual(counts["shifted_rows_unresolved"], 0)
        self.assertEqual(counts["sonoma_memo_rows_realigned"], 0)
        self.assertEqual(cell(df, 1, "NO_FA_DR"), "Some other text")
        self.assertEqual(cell(df, 1, "DEM_OR_DES_UNITS"), "x")


class WorkbookDateTests(unittest.TestCase):
    """Workbook phase dates are copied into recovered rows, so the date rule judges them too."""
    DATES = {"A2_5_Date": "2023-04-05 00:00:00", "A2_8_Date": "2023-06-07 00:00:00",
             "A2_10_Date": "2023-08-09 00:00:00"}

    def test_mapping_copies_dates_as_iso_text(self):
        """§10.1 failure caught: the asserted behavior “mapping copies dates as iso text” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        mapped = cleaner.map_a2_row_to_apr_record(a2_candidate("ADU", "R", 5, **self.DATES), line_identity())
        self.assertEqual([mapped[c] for c in ("ENT_APPROVE_DT1", "BP_ISSUE_DT1", "CO_ISSUE_DT1")],
                         ["2023-04-05", "2023-06-07", "2023-08-09"])

    def test_blank_or_unparseable_workbook_date_is_not_mapped(self):
        """§10.1 failure caught: the asserted behavior “blank or unparseable workbook date is not mapped” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        row = a2_candidate("ADU", "R", 5, A2_5_Date="", A2_8_Date="5", A2_10_Date="Date Issued")
        mapped = cleaner.map_a2_row_to_apr_record(row, line_identity())
        self.assertFalse({"ENT_APPROVE_DT1", "BP_ISSUE_DT1", "CO_ISSUE_DT1"} & set(mapped))

    def update(self, existing, **a2_dates):
        cols = [*cleaner.IDENTITY_KEY_COLS, "UNIT_CAT", "TENURE", "ENT_APPROVE_DT1", "BP_ISSUE_DT1", "CO_ISSUE_DT1"]
        base = line_identity()
        df = pd.DataFrame([[base[c] for c in cleaner.IDENTITY_KEY_COLS] + ["ADU", "Renter"] + existing], columns=cols)
        found = {"candidates": [a2_candidate("ADU", "R", 5, **a2_dates)], "match_stage_used": "apn_only",
                 "excel_row_numbers": [5]}
        restorations, differences = [], []
        with patch.object(cleaner, "_resolve_workbook_path", return_value=Path("Town2024.xlsm")), \
                patch.object(cleaner, "_load_a2_rows_with_indexes", return_value={}), \
                patch.object(cleaner, "_find_a2_matches", return_value=found):
            result = cleaner._process_truncated_identity(
                line_identity(), {}, {}, df, cleaner._build_identity_index(df),
                restorations=restorations, workbook_differences=differences)
        return df, result[0], restorations, differences

    def test_update_fills_blank_keeps_equal_and_reports_different(self):
        """§10.1 failure caught: the asserted behavior “update fills blank keeps equal and reports different” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counters, restorations, differences = self.update(["", "2023-06-07", "2022-01-01"], **self.DATES)
        self.assertEqual(list(df.loc[0, ["ENT_APPROVE_DT1", "BP_ISSUE_DT1", "CO_ISSUE_DT1"]]),
                         ["2023-04-05", "2023-06-07", "2023-08-09"])
        self.assertEqual(counters["upsert_dates_filled"], 1)
        self.assertEqual(counters["upsert_dates_differing"], 1)
        self.assertEqual(restorations, [(1, "workbook_update", Path("Town2024.xlsm"))])
        self.assertEqual([(r["source"], r["stage"], r["value_as_entered"], r["interpreted_value"])
                          for r in differences], [(1, "completion", "2022-01-01", "2023-08-09")])

    def test_blank_workbook_date_keeps_csv_date(self):
        """§10.1 failure caught: the asserted behavior “blank workbook date keeps csv date” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, counters, _, differences = self.update(["2020-02-02", "", ""], A2_5_Date="")
        self.assertEqual(df.at[0, "ENT_APPROVE_DT1"], "2020-02-02")
        self.assertEqual((counters["upsert_dates_filled"], counters["upsert_dates_differing"]), (0, 0))
        self.assertEqual(differences, [])


class TextSplitTests(unittest.TestCase):
    """A text column split at a comma pushes its tail one cell right; siblings fix the layout."""
    FRAG1 = 'ABAG Paper \\Affordability\\\\" (September 8'

    def split_row(self, **over):
        return valid_layout_row(NO_FA_DR=self.FRAG1, TERM_AFF_DR='2021)"', DEM_DES_UNITS="", DEM_OR_DES_UNITS="0",
                                DEM_DES_UNITS_OWN_RENT="0", DENSITY_BONUS_TOTAL="0",
                                DENSITY_BONUS_NUMBER_OTHER_INCENTIVES="0", DENSITY_BONUS_INCENTIVES="0",
                                DENSITY_BONUS_RECEIVE_REDUCTION="", NOTES="", **over)

    def test_split_note_realigned_and_listed(self):
        """§10.1 failure caught: the asserted behavior “split note realigned and listed” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, recon, counts = load(to_text([self.split_row()]))
        self.assertEqual(cell(df, 0, "NO_FA_DR"), self.FRAG1 + ",2021)")
        self.assertEqual([cell(df, 0, c) for c in ("TERM_AFF_DR", "DEM_DES_UNITS", "DEM_OR_DES_UNITS",
                                                    "DEM_DES_UNITS_OWN_RENT", "DENSITY_BONUS_TOTAL",
                                                    "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES",
                                                    "DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION",
                                                    "NOTES")],
                         ["", "0", "0", "0", "0", "0", "", "", ""])
        self.assertEqual(counts["shifted_rows_realigned_merge_text"], 1)
        (rec,) = recon
        self.assertEqual(rec["repair"], "shifted_merge_text")
        self.assertEqual(rec["columns_lost"], "NOTES")
        # Hand-derived: the tail moves left one cell, so only cells whose left neighbour differs change.
        self.assertEqual(rec["columns_rebuilt"], "NO_FA_DR|TERM_AFF_DR|DEM_DES_UNITS|DENSITY_BONUS_INCENTIVES")

    def test_unsettled_row_left_and_counted(self):
        """§10.1 failure caught: the asserted behavior “unsettled row left and counted” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        row = self.split_row()
        row[HEADER.index("DEM_DES_UNITS")] = "free text"
        df, _, recon, counts = load(to_text([row]))
        self.assertEqual(cell(df, 0, "TERM_AFF_DR"), '2021)"')
        self.assertEqual(counts["text_split_rows_unresolved"], 1)
        self.assertEqual(recon, [])

    def assert_left_and_counted(self, row, expected_term):
        df, _, recon, counts = load(to_text([row]))
        self.assertEqual(cell(df, 0, "TERM_AFF_DR"), expected_term)
        self.assertEqual((counts["text_split_rows_unresolved"], counts["shifted_rows_realigned_merge_text"]), (1, 0))
        self.assertEqual(recon, [])

    def test_fragment_without_closing_quote_left(self):
        """§10.1 failure caught: the asserted behavior “fragment without closing quote left” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

Without the closing quote there is nothing to drop; joining would cut a real character."""
        row = self.split_row()
        row[HEADER.index("TERM_AFF_DR")] = "2021)"
        self.assert_left_and_counted(row, "2021)")

    def test_blank_first_piece_left(self):
        """§10.1 failure caught: the asserted behavior “blank first piece left” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

A split note has a first piece; a blank NO_FA_DR would join to ',2021)'."""
        row = self.split_row()
        row[HEADER.index("NO_FA_DR")] = ""
        self.assert_left_and_counted(row, '2021)"')

    def test_non_numeric_demolition_count_left(self):
        """§10.1 failure caught: the asserted behavior “non numeric demolition count left” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

The cell that would become DEM_DES_UNITS is text: the siblings' layout is not matched."""
        row = self.split_row()
        row[HEADER.index("DEM_OR_DES_UNITS")] = "Demolished"
        self.assert_left_and_counted(row, '2021)"')

    def test_legitimate_term_values_untouched(self):
        """§10.1 failure caught: the asserted behavior “legitimate term values untouched” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        rows = [valid_layout_row(APN=str(i), NO_FA_DR="text", TERM_AFF_DR=v, DEM_DES_UNITS="0")
                for i, v in enumerate(["N/A", "1,000", "55", "", "n/a"])]
        df, _, recon, counts = load(to_text(rows))
        self.assertEqual([cell(df, i, "TERM_AFF_DR") for i in range(5)], ["N/A", "1,000", "55", "", "n/a"])
        self.assertEqual((counts["shifted_rows_realigned_merge_text"], counts["text_split_rows_unresolved"]), (0, 0))

    def test_real_napa_and_danville_lines(self):
        """§10.1 failure caught: the asserted behavior “real napa and danville lines” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df, _, _, counts = load(HEADER_LINE + "\n" + raw_file_line(4658) + "\n")
        self.assertTrue(cell(df, 0, "NO_FA_DR").endswith("(September 8,2021)"))
        self.assertEqual((cell(df, 0, "TERM_AFF_DR"), cell(df, 0, "DEM_DES_UNITS"), cell(df, 0, "DEM_OR_DES_UNITS")),
                         ("", "0", "0"))
        df, _, _, counts = load(HEADER_LINE + "\n" + raw_file_line(121889) + "\n")
        self.assertTrue(cell(df, 0, "NO_FA_DR").endswith("in the range of 851 sf to 1,200 sf."))
        self.assertEqual(cell(df, 0, "TERM_AFF_DR"), "")


class LoadEquivalenceTests(unittest.TestCase):
    def test_same_text_without_triggers(self):
        """§10.1 failure caught: the asserted behavior “same text without triggers” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        rows = [
            valid_layout_row(APN="A1", PROJECT_NAME="multi\nline, quoted", NO_ENTITLEMENTS="3",
                             ENT_APPROVE_DT1="2023-04-05", NOTES="NULL", VLOW_INCOME_DR="NULL"),
            valid_layout_row(APN="A2", BP_ISSUE_DT1="2023-01-02", NO_BUILDING_PERMITS="1", DEM_DES_UNITS="0"),
            ["TOWN", "Alameda", "2023", "", "SHORT"],
        ]
        text = to_text(rows)
        got = as_text(load(text)[0])
        want = as_text(pd.read_csv(io.StringIO(text), dtype=str, on_bad_lines="skip"))
        pd.testing.assert_frame_equal(got, want)


MERGE_357383_CHANGED = [
    "PROJECT_NAME", "JURS_TRACKING_ID", "UNIT_CAT", "TENURE", "VLOW_INCOME_DR", "VLOW_INCOME_NDR",
    "ENT_APPROVE_DT1", "BP_VLOW_INCOME_DR", "BP_ISSUE_DT1", "CO_VLOW_INCOME_DR", "CO_ABOVE_MOD_INCOME",
    "CO_ISSUE_DT1", "EXTR_LOW_INCOME_UNITS", "APPROVE_SB35", "INFILL_UNITS", "FIN_ASSIST_NAME", "DR_TYPE",
    "NO_FA_DR", "DEM_OR_DES_UNITS", "DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION"]
# Raw line 464036 (SANTA CLARA 2022) swallows five cells into the quoted project text; the repair
# moves every later cell left by six. Columns APN..NOTES whose cell differs before/after (derived
# by comparing the csv-parsed line with the loaded row, NULL = blank).
_CHANGED_464036_APN_TO_NOTES = {
    "APN", "STREET_ADDRESS", "PROJECT_NAME", "JURS_TRACKING_ID", "UNIT_CAT", "TENURE", "VLOW_INCOME_DR",
    "VLOW_INCOME_NDR", "LOW_INCOME_DR", "LOW_INCOME_NDR", "MOD_INCOME_DR", "MOD_INCOME_NDR",
    "ENT_APPROVE_DT1", "BP_MOD_INCOME_DR", "BP_ISSUE_DT1", "CO_MOD_INCOME_DR", "CO_ABOVE_MOD_INCOME",
    "CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS", "APPROVE_SB35", "FIN_ASSIST_NAME", "DR_TYPE", "NO_FA_DR",
    "TERM_AFF_DR", "DEM_DES_UNITS", "DENSITY_BONUS_TOTAL", "DENSITY_BONUS_NUMBER_OTHER_INCENTIVES",
    "DENSITY_BONUS_INCENTIVES", "DENSITY_BONUS_RECEIVE_REDUCTION", "NOTES"}


class ReconstructedDiagnosticTests(unittest.TestCase):
    def test_every_rebuilt_row_listed(self):
        """§10.1 failure caught: the asserted behavior “every rebuilt row listed” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        opener = r'"\\""'
        lines = [HEADER_LINE,
                 raw_file_line(357383), raw_file_line(136226), raw_file_line(623464),
                 ",".join(row(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner",
                              PRIOR_APN=opener))]
        text = "\n".join(lines) + "\n"
        split_parent = ["TOWN", "San Diego", "2018", "", "P", "A", "GENESIS"] + ["NULL"] * 45
        split_tail = (['MILLENIA"', "T9", "2 to 4", "Owner"] + ["0"] * 7 + ["", "0"] + ["0"] * 7 + ["2018-03-27", "3"]
                      + ["0"] * 7 + ["2019-01-25", "3"] + ["0"] * 15 + ["NULL"] * 6)
        text += to_text([SonomaMemoTests().memo_row(), split_parent, split_tail,
                         row(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner",
                             APN='016709102"""') + ["NULL"],
                         row(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", UNIT_CAT="SFD", TENURE="Owner",
                             NOTES="first part"),
                         ["second", 'part"'] + ["NULL"] * 50]).split("\n", 1)[1]
        fixed, _, _, _, _, openers = repair_text(text)
        df, rejects, reconstructed, counts = load_path(fixed, openers)
        recon = pd.DataFrame(reconstructed)
        kinds = sorted(recon["repair"])
        self.assertEqual(kinds, ["notes_fold", "opener_quote_emptied", "overwide_trim", "shifted_merge",
                                 "shifted_merge_next", "shifted_unmerge", "sonoma_memo", "split_rejoin"])
        by = recon.set_index("repair")
        self.assertEqual(by.loc["overwide_trim", "columns_rebuilt"], "APN")
        self.assertEqual(by.loc["notes_fold", "columns_rebuilt"], "NOTES")
        self.assertEqual(by.loc["sonoma_memo", "columns_lost"],
                         "DENSITY_BONUS_INCENTIVES|DENSITY_BONUS_RECEIVE_REDUCTION|NOTES")
        # Each list is the cell diff of the record before/after its repair, derived by comparing the
        # csv-parsed raw line with the loaded row (NULL token = blank); sonoma by hand from memo_row().
        self.assertEqual(by.loc["shifted_merge", "columns_rebuilt"], "|".join(MERGE_357383_CHANGED))
        self.assertEqual(by.loc["shifted_merge", "columns_lost"], "DENSITY_BONUS_RECEIVE_REDUCTION|NOTES")
        self.assertEqual(by.loc["sonoma_memo", "columns_rebuilt"],
                         "NO_FA_DR|TERM_AFF_DR|DEM_DES_UNITS|DEM_OR_DES_UNITS|DEM_DES_UNITS_OWN_RENT|"
                         "DENSITY_BONUS_TOTAL|DENSITY_BONUS_INCENTIVES|DENSITY_BONUS_RECEIVE_REDUCTION|NOTES")
        self.assertEqual(by.loc["split_rejoin", "columns_rebuilt"].split("|"),
                         [c for c in HEADER[6:] if c != "ENT_APPROVE_DT1"])

    def test_rebuilt_columns_are_the_cell_diff(self):
        """§10.1 failure caught: the asserted behavior “rebuilt columns are the cell diff” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

Shifted rows move every later cell; the list names each column that changed, APN to NOTES."""
        self.assertEqual(self.rebuilt_of(357383), MERGE_357383_CHANGED)
        got = self.rebuilt_of(464036)
        want = [c for c in HEADER[HEADER.index("APN"):] if c in _CHANGED_464036_APN_TO_NOTES]
        self.assertEqual([c for c in got if HEADER.index(c) >= HEADER.index("APN")], want)
        self.assertGreater(len(want), 20)
        self.assertEqual(got[0], "PRIOR_APN")

    def rebuilt_of(self, n):
        text = HEADER_LINE + "\n" + raw_file_line(n) + "\n"
        _, _, reconstructed, _ = load(text)
        (rec,) = reconstructed
        return rec["columns_rebuilt"].split("|")


def line_identity(**kwargs):
    base = dict(zip(cleaner.IDENTITY_KEY_COLS, ["Town", "County", "2024", "P1", "1 Main St", "ID1"]))
    base.update(UNIT_CAT="ADU", TENURE="Renter")
    base.update(kwargs)
    return base


def a2_candidate(unit, tenure, excel_row, **extra):
    return {"A2_1_ID": "ID1", "A2_1_Current": "P1", "A2_1_Address": "1 Main St", "A2_2_Unit": unit,
            "A2_3_Tenure": tenure, "__excel_row_number": excel_row, **extra}


class LineFieldNarrowingTests(unittest.TestCase):
    COLS = [*cleaner.IDENTITY_KEY_COLS, "UNIT_CAT", "TENURE"]

    def process(self, candidates, df_rows):
        df = pd.DataFrame(df_rows, columns=self.COLS)
        found = {"candidates": candidates, "match_stage_used": "tracking_id",
                 "excel_row_numbers": [c["__excel_row_number"] for c in candidates]}
        with patch.object(cleaner, "_resolve_workbook_path", return_value=Path("Town2024.xlsm")), \
                patch.object(cleaner, "_load_a2_rows_with_indexes", return_value={}), \
                patch.object(cleaner, "_find_a2_matches", return_value=found):
            result = cleaner._process_truncated_identity(
                line_identity(), {}, {}, df, cleaner._build_identity_index(df))
        return df, result

    def test_unit_tenure_pick_one(self):
        """§10.1 failure caught: the asserted behavior “unit tenure pick one” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        row_in_df = line_identity()
        row_in_df.update(UNIT_CAT="adu", TENURE="renter")
        df, result = self.process([a2_candidate("SFD", "O", 390), a2_candidate("ADU", "R", 420)],
                                  [[row_in_df[c] for c in self.COLS]])
        self.assertEqual(result[0]["upsert_update"], 1)
        self.assertEqual(df.at[0, "UNIT_CAT"], "ADU")

    def test_identities_split_by_unit_tenure(self):
        """§10.1 failure caught: the asserted behavior “identities split by unit tenure” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        rows = pd.DataFrame([line_identity(UNIT_CAT="SFD", TENURE="Owner"), line_identity()])
        self.assertEqual(len(cleaner._dedupe_truncated_identities(rows)), 2)

    def test_indistinguishable_unchanged(self):
        """§10.1 failure caught: the asserted behavior “indistinguishable unchanged” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        candidates = [a2_candidate("ADU", "R", 390, A2_21_Notes="a"), a2_candidate("ADU", "R", 420, A2_21_Notes="b")]
        df, result = self.process(candidates, [[line_identity()[c] for c in self.COLS]])
        self.assertEqual(result[0]["upsert_ambiguous"], 1)
        self.assertEqual(result[1][0]["ambiguity_stage"], "xlsm_multi_match")


class DtypeTests(unittest.TestCase):
    def test_year_int_matches_string_line(self):
        """§10.1 failure caught: the asserted behavior “year int matches string line” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        base = line_identity()
        df = pd.DataFrame([[base[c] for c in cleaner.IDENTITY_KEY_COLS]] * 2, columns=cleaner.IDENTITY_KEY_COLS)
        df["YEAR"] = pd.array([2023, pd.NA], dtype="Int64")
        matches = cleaner._identity_matches(cleaner._build_identity_index(df), line_identity(YEAR="2023", UNIT_CAT="", TENURE=""))
        self.assertEqual(list(matches), [0])

    def test_update_keeps_int64(self):
        """§10.1 failure caught: the asserted behavior “update keeps int64” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df = pd.DataFrame({"YEAR": pd.array([2020, pd.NA], dtype="Int64"),
                           "NO_BUILDING_PERMITS": pd.array([0, 1], dtype="Int64")})
        cleaner._apply_mapped_to_df_row(df, 0, {"YEAR": "2023", "NO_BUILDING_PERMITS": "2"})
        self.assertEqual([str(df[c].dtype) for c in df.columns], ["Int64", "Int64"])
        self.assertEqual([df.at[0, "YEAR"], df.at[0, "NO_BUILDING_PERMITS"]], [2023, 2])


class VocabularyTests(unittest.TestCase):
    def test_years_match_maps(self):
        """§10.1 failure caught: the asserted behavior “years match maps” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        sys.path.insert(0, str(REPO))
        try:
            from maps import build_maps
        finally:
            sys.path.remove(str(REPO))
        self.assertEqual(build_maps.YEARS, (min(cleaner.VALID_YEARS), max(cleaner.VALID_YEARS)))


class IdentityPreservedTests(unittest.TestCase):
    """A workbook update/append never rewrites identity columns with normalized (upper-cased) values."""
    COLS = LineFieldNarrowingTests.COLS

    def process(self, df_rows, candidates, line):
        df = pd.DataFrame(df_rows, columns=self.COLS)
        identity = cleaner._dedupe_truncated_identities(pd.DataFrame([line])).iloc[0]
        found = {"candidates": candidates, "match_stage_used": "apn_only",
                 "excel_row_numbers": [c["__excel_row_number"] for c in candidates]}
        with patch.object(cleaner, "_resolve_workbook_path", return_value=Path("Irvine2024.xlsm")), \
                patch.object(cleaner, "_load_a2_rows_with_indexes", return_value={}), \
                patch.object(cleaner, "_find_a2_matches", return_value=found):
            result = cleaner._process_truncated_identity(
                identity, {}, {}, df, cleaner._build_identity_index(df))
        return df, result

    LINE = dict(zip(cleaner.IDENTITY_KEY_COLS, ["Irvine", "Orange", "2024", "p-1", "1 Main St", "id1"]),
                UNIT_CAT="ADU", TENURE="Renter")

    def test_identities_keep_source_case(self):
        """§10.1 failure caught: the asserted behavior “identities keep source case” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        identities = cleaner._dedupe_truncated_identities(pd.DataFrame([self.LINE]))
        self.assertEqual(identities.iloc[0]["CNTY_NAME"], "Orange")
        self.assertEqual(identities.iloc[0]["JURIS_NAME"], "Irvine")

    def test_update_keeps_existing_identity_values(self):
        """§10.1 failure caught: the asserted behavior “update keeps existing identity values” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        existing = {**self.LINE, "APN": "p-1", "STREET_ADDRESS": "1 main St", "JURS_TRACKING_ID": "id1"}
        candidate = a2_candidate("ADU", "R", 390, A2_1_Current="P-1", A2_1_Address="1 MAIN ST", A2_1_ID="ID1")
        df, result = self.process([[existing[c] for c in self.COLS]], [candidate], self.LINE)
        self.assertEqual(result[0]["upsert_update"], 1)
        for col in cleaner.IDENTITY_KEY_COLS:
            self.assertEqual(df.at[0, col], existing[col], col)
        self.assertEqual(df.at[0, "CNTY_NAME"], "Orange")

    def test_append_uses_source_line_identity(self):
        """§10.1 failure caught: the asserted behavior “append uses source line identity” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        candidate = a2_candidate("ADU", "R", 390, A2_1_Current="WB-APN", A2_1_Address="WB ADDR", A2_1_ID="WB-ID")
        df, result = self.process([], [candidate], self.LINE)
        self.assertEqual(result[0]["upsert_append"], 1)
        accepted, withheld = cleaner._screen_pending_appends(df[cleaner.IDENTITY_KEY_COLS].copy(), df, [result[2]])
        self.assertEqual(withheld, [])
        for col in cleaner.IDENTITY_KEY_COLS:
            self.assertEqual(accepted[0][col], self.LINE[col], col)


class LiteralTokenTests(unittest.TestCase):
    """Text loads without default NA parsing: only blank (and the export's NULL marker) is missing."""

    def test_na_like_tokens_survive(self):
        """§10.1 failure caught: the asserted behavior “na like tokens survive” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        r = valid_layout_row(APN="N/A", PROJECT_NAME="N/A", STREET_ADDRESS="n/a", JURS_TRACKING_ID="NA",
                             NOTES="None", FIN_ASSIST_NAME="null", DR_TYPE="NULL")
        df = load(to_text([r]))[0]
        self.assertEqual([cell(df, 0, c) for c in ("APN", "PROJECT_NAME", "STREET_ADDRESS", "JURS_TRACKING_ID",
                                                    "NOTES", "FIN_ASSIST_NAME")],
                         ["N/A", "N/A", "n/a", "NA", "None", "null"])
        self.assertTrue(pd.isna(df["DR_TYPE"].iloc[0]))
        self.assertTrue(pd.isna(df["PRIOR_APN"].iloc[0]))

    def test_whole_number_column_with_token_stays_text(self):
        """§10.1 failure caught: the asserted behavior “whole number column with token stays text” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        rows = [valid_layout_row(APN="a", NO_ENTITLEMENTS="N/A", NO_BUILDING_PERMITS="3"),
                valid_layout_row(APN="b", NO_ENTITLEMENTS="2", NO_BUILDING_PERMITS="4")]
        df = load(to_text(rows))[0]
        self.assertEqual([cell(df, i, "NO_ENTITLEMENTS") for i in (0, 1)], ["N/A", "2"])
        self.assertTrue(pd.api.types.is_string_dtype(df["NO_ENTITLEMENTS"]) or df["NO_ENTITLEMENTS"].dtype == object)
        self.assertEqual(str(df["NO_BUILDING_PERMITS"].dtype), "Int64")


class LoneQuoteTests(unittest.TestCase):
    def test_kept_opener_cells_survive_others_cleared(self):
        self.assert_filed_text({"NO_FA_DR": '"', "NOTES": ""}, from_openers=True)
        self.assert_filed_text({"NO_FA_DR": '"', "NOTES": '"', "FIN_ASSIST_NAME": '"'})

    def test_default_clears_every_lone_quote(self):
        self.assert_filed_text({"NO_FA_DR": 'Used HCD Affordability Calculator to determine affordability level"',
                                "NOTES": '"'})

    def assert_filed_text(self, fields, *, from_openers=False):
        entered = dict.fromkeys(fields, r'"\\""') if from_openers else fields
        row = valid_layout_row(BP_ISSUE_DT1="2023-05-09", NO_BUILDING_PERMITS="1",
                               BP_ABOVE_MOD_INCOME="1", **entered)
        source_text = HEADER_LINE + "\n" + ",".join(row) + "\n" if from_openers else to_text([row])
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            (root / "tablea2.csv").write_text(source_text, encoding="utf-8")
            cleaner.run_repair(root, root)
            with (root / "tablea2_cleaned_parsefilter_repair.csv").open(encoding="utf-8", newline="") as stream:
                (actual,) = csv.DictReader(stream)
        self.assertEqual({c: actual[c] for c in fields}, fields)

    def test_loader_reports_kept_opener_rows(self):
        """§10.1 failure caught: the asserted behavior “loader reports kept opener rows” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        opener = r'"\\""'
        text = "\n".join([
            HEADER_LINE,
            raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", PRIOR_APN="p"),
            raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NO_FA_DR=opener),
            raw_line(JURIS_NAME="TOWN", CNTY_NAME="Alameda", YEAR="2023", NOTES=opener)]) + "\n"
        result = repair_text(text)
        df = load_path(result[0], result[5])[0]
        self.assertEqual(list(df.attrs["opener_quote_kept_rows"]), [1])


STAGE_TIER_TOTALS = (("", "NO_ENTITLEMENTS"), ("BP_", "NO_BUILDING_PERMITS"), ("CO_", "NO_OTHER_FORMS_OF_READINESS"))
INCOME_TIERS = ("VLOW_INCOME_DR", "VLOW_INCOME_NDR", "LOW_INCOME_DR", "LOW_INCOME_NDR", "MOD_INCOME_DR",
                "MOD_INCOME_NDR", "ABOVE_MOD_INCOME")
REALIGNING_REPAIRS = ("sonoma_memo", "split_rejoin", "notes_fold")


def tier_sum_violations(header, fields):
    """Stages (ENT, BP, CO) whose 7 income-tier cells do not sum to the stage total (blank/NULL = 0)."""
    ix = {c: i for i, c in enumerate(header)}
    count = lambda v: 0 if v in ("", "NULL") else int(v) if re.fullmatch(r"-?\d+", v) else None
    bad = []
    for prefix, total in STAGE_TIER_TOTALS:
        tiers = [count(fields[ix[prefix + t]]) for t in INCOME_TIERS]
        stage_total = count(fields[ix[total]])
        if None in tiers or stage_total is None or sum(tiers) != stage_total:
            bad.append(total)
    return bad


class TierSumGateTests(unittest.TestCase):
    def good_row(self):
        return valid_layout_row(VLOW_INCOME_DR="1", LOW_INCOME_NDR="2", NO_ENTITLEMENTS="3",
                                BP_ABOVE_MOD_INCOME="4", NO_BUILDING_PERMITS="4")

    def test_aligned_row_passes(self):
        """§10.1 failure caught: the asserted behavior “aligned row passes” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        self.assertEqual(tier_sum_violations(HEADER, self.good_row()), [])

    def test_row_misaligned_by_one_column_is_flagged(self):
        """§10.1 failure caught: the asserted behavior “row misaligned by one column is flagged” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        good = self.good_row()
        first = HEADER.index("VLOW_INCOME_DR")
        shifted = good[:first] + [""] + good[first:-1]
        # One cell right: ENT/BP/CO tiers each pick up a neighbouring stage's cell and the totals
        # read the cell before them (hand-derived: all three stages break).
        self.assertEqual(tier_sum_violations(HEADER, shifted),
                         ["NO_ENTITLEMENTS", "NO_BUILDING_PERMITS", "NO_OTHER_FORMS_OF_READINESS"])


class MissingIdentifierTests(unittest.TestCase):
    """N/A-like APN / tracking id is missing information: compared as blank, text kept."""

    def test_identity_key_treats_token_as_blank(self):
        """§10.1 failure caught: the asserted behavior “identity key treats token as blank” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        for col in ("APN", "JURS_TRACKING_ID"):
            for token in ("N/A", "n/a", "NA", "None", "null", ""):
                with self.subTest(col=col, token=token):
                    self.assertEqual(cleaner._identity_key(line_identity(**{col: token})),
                                     cleaner._identity_key(line_identity(**{col: ""})))
        self.assertNotEqual(cleaner._identity_key(line_identity(APN="N/A")),
                            cleaner._identity_key(line_identity(APN="P2")))
        self.assertEqual(cleaner._identity_key(line_identity(STREET_ADDRESS="N/A"))[4], "N/A")

    def test_workbook_lookup_ignores_token_ids(self):
        """§10.1 failure caught: the asserted behavior “workbook lookup ignores token ids” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        row = {"A2_1_ID": "N/A", "A2_1_Current": "n/a", "A2_1_Address": "1 Main St", "__excel_row_number": 5}
        idx = {"id_map": {}, "pair_map": {("", "1 MAIN ST"): [row]}, "apn_map": {}}
        found = cleaner._find_a2_matches(idx, line_identity(JURS_TRACKING_ID="n/a", APN="N/A"))
        self.assertEqual(found["match_stage_used"], "apn_address_pair")
        self.assertEqual(found["candidates"], [row])

    def test_workbook_index_keys_token_as_blank(self):
        """§10.1 failure caught: the asserted behavior “workbook index keys token as blank” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        with patch.object(cleaner.pd, "read_excel", return_value=pd.DataFrame(
                [["A2_1_ID", "A2_18_Affordable", "A2_1_Current", "A2_1_Address"],
                 ["N/A", "x", "NA", "1 Main St"]])):
            idx = cleaner._load_a2_rows_with_indexes("w.xlsm", {})
        self.assertEqual(idx["id_map"], {})
        self.assertEqual(list(idx["pair_map"]), [("", "1 MAIN ST")])


class WholeNumberTokenTests(unittest.TestCase):
    def test_oversized_count_degrades_column_instead_of_raising(self):
        """§10.1 failure caught: the asserted behavior “oversized count degrades column instead of raising” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        df = pd.DataFrame({"NO_BUILDING_PERMITS": pd.array([1, 2], dtype="Int64")})
        cleaner._apply_mapped_to_df_row(df, 0, {"NO_BUILDING_PERMITS": "99999999999999999999"})
        self.assertEqual(str(df["NO_BUILDING_PERMITS"].dtype), "object")
        self.assertEqual(df.at[0, "NO_BUILDING_PERMITS"], "99999999999999999999")

    def test_update_with_literal_token_degrades_column_and_keeps_text(self):
        """§10.1 failure caught: the asserted behavior “update with literal token degrades column and keeps text” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        for token in ("N/A", "None", "NULL"):
            with self.subTest(token=token):
                df = pd.DataFrame({"NO_BUILDING_PERMITS": pd.array([1, 2], dtype="Int64")})
                cleaner._apply_mapped_to_df_row(df, 0, {"NO_BUILDING_PERMITS": token})
                self.assertEqual(str(df["NO_BUILDING_PERMITS"].dtype), "object")
                self.assertEqual(df.at[0, "NO_BUILDING_PERMITS"], token)

    def test_one_definition_of_missing(self):
        """§10.1 failure caught: the asserted behavior “one definition of missing” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        for token in ["N/A", "N-A", "n.a.", "NA", "None", "null", "NULL", " N / A "]:
            with self.subTest(token=token):
                self.assertEqual(cleaner._norm_id(token), "")
                tokens = cleaner._append_identity_tokens(line_identity(APN=token))[1]
                self.assertEqual({t for t in tokens if t[0] == "APN"}, set())
        for real in ["NA-1", "N1", "0397-161-52", "NONE-7"]:
            with self.subTest(real=real):
                self.assertNotEqual(cleaner._norm_id(real), "")


class WorkbookLiteralTextTests(unittest.TestCase):
    """The workbook reader, like the CSV load, treats only a blank cell as missing."""

    def load_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Town2023.xlsx"
            pd.DataFrame([["A2_1_ID", "A2_18_Affordable", "A2_1_Current", "A2_1_Address", "A2_1_Name", "A2_21_Notes"],
                          ["N/A", "n/a", "NA", "1 Main St", "N/A", "None"],
                          ["T9", "", "P9", "2 Main St", "", ""]]).to_excel(
                path, sheet_name="Table A2", header=False, index=False)
            return cleaner._load_a2_rows_with_indexes(path, {})

    def test_literal_tokens_reach_the_mapped_record(self):
        """§10.1 failure caught: the asserted behavior “literal tokens reach the mapped record” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        idx = self.load_fixture()
        first = idx["rows"][0]
        self.assertEqual([first[c] for c in ("A2_1_ID", "A2_18_Affordable", "A2_1_Current", "A2_1_Name", "A2_21_Notes")],
                         ["N/A", "n/a", "NA", "N/A", "None"])
        mapped = cleaner.map_a2_row_to_apr_record(first, line_identity())
        self.assertEqual((mapped["PROJECT_NAME"], mapped["NO_FA_DR"], mapped["NOTES"], mapped["APN"],
                          mapped["JURS_TRACKING_ID"]), ("N/A", "n/a", "None", "NA", "N/A"))

    def test_blank_cell_still_blank(self):
        """§10.1 failure caught: the asserted behavior “blank cell still blank” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        second = self.load_fixture()["rows"][1]
        self.assertEqual((second["A2_18_Affordable"], second["A2_1_Name"]), ("", ""))

    def test_index_keys_read_tokens_as_missing_identifiers(self):
        """§10.1 failure caught: the asserted behavior “index keys read tokens as missing identifiers” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        idx = self.load_fixture()
        self.assertEqual(sorted(idx["id_map"]), ["T9"])
        self.assertEqual(sorted(idx["apn_map"]), ["P9"])
        self.assertEqual(sorted(idx["pair_map"]), [("", "1 MAIN ST"), ("P9", "2 MAIN ST")])


class DriftTests(unittest.TestCase):
    def test_counties_match_reference_geojson(self):
        """§10.1 failure caught: the asserted behavior “counties match reference geojson” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        geo = json.loads((REPO / "maps/reference/jurisdictions.geojson").read_text(encoding="utf-8"))
        whole = {re.sub(r"\s+COUNTY$", "", f["properties"]["county_name"]).strip()
                 for f in geo["features"] if f["properties"]["geo_type"] == "county_whole"}
        self.assertEqual({c.upper() for c in cleaner.CA_COUNTIES}, whole)

    def test_chart_unit_categories_match_template_spec(self):
        """§10.1 failure caught: the asserted behavior “chart unit categories match template spec” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        spec = json.loads((REPO / "data-cleanup/template_spec.json").read_text(encoding="utf-8"))
        (rule,) = [r for r in spec["rules"] if r["apr_column"] == "UNIT_CAT" and r["type"] == "list"]
        spec = importlib.util.spec_from_file_location('apr_data', REPO / 'data-cleanup' / 'apr_data.py')
        apr_data = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(apr_data)
        codes = apr_data.UNIT_CAT_CODES_TOP_TO_BOTTOM
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(set(codes), set(rule["formula1"].strip('"').split(",")))


def record_starts(path):
    """Start line of every csv record in the file: the previous record's `reader.line_num` + 1."""
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        starts, previous = [], 0
        for _ in reader:
            starts.append(previous + 1)
            previous = reader.line_num
    return starts


class RawLineAccessTests(unittest.TestCase):
    def test_streamed_line_equals_splitlines(self):
        """§10.1 failure caught: the asserted behavior “streamed line equals splitlines” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

`raw_file_line` reads lines of the file; `splitlines()` splits on more separators than a newline.
No line of the file holds one, so line n of both is the same text."""
        with open(RAW_PATH, encoding="utf-8", errors="replace") as fh:
            odd = [n for n, line in enumerate(fh, 1) if line.splitlines() != [line.rstrip("\n")]]
        self.assertEqual(odd, [])


class RealFileTests(unittest.TestCase):
    def test_record_starts(self):
        """§10.1 failure caught: the asserted behavior “record starts” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        with tempfile.TemporaryDirectory() as directory:
            fixed = Path(directory) / "repaired.csv"
            _, _, closer_lines, host_closer_repairs, _, _, _ = cleaner._repair_stream(RAW_PATH, fixed)
            self.assertEqual(set(record_starts(fixed)), set(record_starts(RAW_PATH)) | closer_lines)
        self.assertEqual(host_closer_repairs, 72)

    def test_pipeline_subprocess_peak_within_target(self):
        """§10.1 failure caught: the asserted behavior “pipeline subprocess peak within target” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

The pipeline child's own `/usr/bin/time -l` peak footprint, not the suite process's."""
        target = json.loads((REPO / "tests/fixtures/memory_targets.json").read_text())["old_export_peak_bytes"]
        self.assertLessEqual(real_run()["peak_footprint_bytes"], target)

    def test_outputs_match_the_old_export_oracle(self):
        """§10.1 failure caught: the asserted behavior “outputs match the old export oracle” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

The 9 output hashes and 54 counters of tests/fixtures/old_export_oracle.json (G1.1, as a test)."""
        run = real_run()
        self.assertEqual(oracle_mismatches(run["out"], run["metrics"]), [])

    def test_oracle_comparison_can_fail(self):
        """A changed output, a missing output and a changed counter are each reported."""
        original = b"year,units\n2025,2\n"
        counters = {"dedup_rows_removed": 1}
        output_names = ("stable.csv", "changed.csv", "missing.csv")
        oracle = {"output_sha256": dict.fromkeys(output_names, hashlib.sha256(original).hexdigest()),
                  "counters": counters.copy()}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in output_names:
                (root / name).write_bytes(original)
            self.assertEqual(oracle_mismatches(directory, counters, oracle=oracle), [])
            (root / "changed.csv").write_bytes(b"year,units\n2025,3\n")
            self.assertEqual(oracle_mismatches(directory, counters, oracle=oracle), ["changed.csv"])
            (root / "missing.csv").unlink()
            self.assertEqual(oracle_mismatches(directory, counters, oracle=oracle), ["changed.csv", "missing.csv"])
            counters["dedup_rows_removed"] += 1
            self.assertEqual(oracle_mismatches(directory, counters, oracle=oracle),
                             ["changed.csv", "missing.csv", "dedup_rows_removed"])

    def test_pipeline_outcomes(self):
        """§10.1 failure caught: the asserted behavior “pipeline outcomes” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case.

One scratch run of the real file; each gate names one failure a reader of the counts would hit."""
        run = real_run()
        m = run["metrics"]
        cleaned = output_columns("tablea2_cleaned_parsefilter_repair.csv", ["TERM_AFF_DR"])
        # G2 upsert outcomes: workbook repairs lost or duplicated. Re-measured 2026-11-19 after literal
        # N/A text stopped being blanked at load: (73, 0, 6, 1, 2, 5, 6) -> (79, 0, 0, 1, 2, 5, 0). The six
        # Hesperia truncated lines whose APN or tracking id is literally "N/A" now match their existing
        # rows (was blank, so unmatched, so six withheld "possible_existing_duplicate" appends).
        self.assertEqual(
            tuple(m[k] for k in ("truncated_identities_resolved_update", "truncated_identities_resolved_append",
                                 "append_candidates_withheld", "truncated_identities_resolved_paired",
                                 "truncated_rows_updated_via_pairing", "truncated_identities_unresolved",
                                 "truncated_identities_ambiguous")),
            (79, 0, 0, 1, 2, 5, 0))
        # G3: distinct permits merged, or copies double-counted
        changes = verification_rows()
        self.assertEqual(m["dedup_rows_removed"], len({r["src"] for r in changes
                                                       if r["action"] == "row_deduplicated"}))
        # G4: records dropped at load
        self.assertEqual(m["overwide_rows_unrepaired"], 0)
        # G5: counts read from shifted columns. Every row a realignment step touched has its three
        # stages' income tiers summing to the stage total.
        checked = [(repair, start, tier_sum_violations(HEADER, fields))
                   for repair, start, fields in run["touched"]
                   if repair in REALIGNING_REPAIRS or repair.startswith("shifted_")]
        self.assertGreater(len(checked), 0)
        self.assertEqual([c for c in checked if c[2]], [])
        # G6: Sonoma text in count columns
        self.assertEqual(m["sonoma_memo_rows_realigned"], 441)
        # G8: a split note left in TERM_AFF_DR (fragment like `2021)"`); nothing left unsettled
        fragments = cleaned["TERM_AFF_DR"][~cleaned["TERM_AFF_DR"].str.fullmatch(r"[\d,]*")
                                           & ~cleaned["TERM_AFF_DR"].str.upper().isin(["N/A", "NA", "NONE", "NULL"])]
        self.assertEqual(list(fragments), [])
        self.assertEqual(m["text_split_rows_unresolved"], 0)
        self.assertEqual(m["shifted_rows_realigned_merge_text"], TEXT_SPLIT_ROWS)
        # G7: "2020.0" published
        dotted = sum(
            int(chunk[c].str.endswith(".0").sum()) for chunk in pd.read_csv(
                run["out"] / "tablea2_cleaned_parsefilter_repair.csv", dtype="string[pyarrow]", keep_default_na=False,
                na_values=[], usecols=run["int64_cols"], chunksize=100_000)
            for c in run["int64_cols"])
        self.assertEqual(dotted, 0)

    def test_county_spelled_one_way(self):
        """§10.1 failure caught: the asserted behavior “county spelled one way” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        real_run()
        both = output_columns("tablea2_cleaned_parsefilter_repair.csv", ["CNTY_NAME", "JURIS_NAME"])
        counties = both["CNTY_NAME"]
        self.assertEqual(counties.nunique(), counties.str.upper().nunique())
        irvine = both.query("JURIS_NAME == 'IRVINE'")
        self.assertGreater(len(irvine), 0)
        self.assertEqual(set(irvine["CNTY_NAME"]), {"Orange"})

    def test_literal_na_text_published(self):
        """§10.1 failure caught: the asserted behavior “literal na text published” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        real_run()
        path = _REAL_RUN["out"] / "tablea2_cleaned_parsefilter_repair.csv"
        literal = sum(int((chunk == "N/A").sum().sum()) for chunk in pd.read_csv(
            path, dtype="string[pyarrow]", keep_default_na=False, na_values=[], chunksize=100_000))
        self.assertGreater(literal, 0)

    def test_pairs_file_has_no_nul_and_lists_blank_id_removals(self):
        """The change log locates each blank-ID copy and the surviving filed row."""
        run = real_run()
        raw = run["verify"].read_text(encoding="utf-8")
        self.assertNotIn(chr(0), raw)
        blank = [r for r in verification_rows() if r["rule"] == "blank_id_copy"]
        known = {("FONTANA", f"{number} BROOK LN") for number in (16321, 16331, 16339, 16359)}
        known.add(("CUDAHY", "3708 Walnut Street"))
        self.assertLessEqual(known, {(r["JURIS_NAME"], r["STREET_ADDRESS"]) for r in blank})
        for record in blank:
            self.assertEqual((record["action"], record["JURS_TRACKING_ID"]), ("row_deduplicated", ""))
            self.assertNotEqual(record["src"], record["related_src"])
            self.assertTrue(record["related_src"])

    def test_opener_quotes_kept_in_no_fa_dr(self):
        """§10.1 failure caught: the asserted behavior “opener quotes kept in no fa dr” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        run = real_run()
        self.assertEqual(run["metrics"]["opener_quote_cells_kept"], 15)
        self.assertEqual(run["metrics"]["opener_quote_cells_kept_after_cleanup"], 15)
        quoted = output_columns("tablea2_cleaned_parsefilter_repair.csv", ["NO_FA_DR"])
        kept_in_output = int((quoted["NO_FA_DR"] == '"').sum())
        self.assertGreater(kept_in_output, 0)


# Rows whose TERM_AFF_DR held a fragment of a split note at load (Napa County 89, Danville 19, Marin
# County 4, Ukiah 2). 109 of them (85/18/4/2) reached the earlier cleaned file; the other 5 (4 Napa,
# 1 Danville) are dropped by the date and dedup filters, so the loader's count is 114.
TEXT_SPLIT_ROWS = 114

NEW_EXPORT_PATH = REPO / "tablea2.csv"
NEW_EXPORT_SHA256 = "a90e8f5bfbac253eca43c7ec98db25095c5ffa8ac9b59529042a6377886f2a5e"
NEW_EXPORT_ORACLE = REPO / "data-cleanup/oracle_outputs/new_export_validyears2025"
_NEW_EXPORT_DRIVER = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('cleaner', sys.argv[1])\n"
    "cleaner = importlib.util.module_from_spec(spec); spec.loader.exec_module(cleaner)\n"
    "cleaner.run_repair(cleaner._REPO_ROOT, sys.argv[3], sys.argv[2], valid_years=range(2018, 2026))\n")


class NewExportTests(unittest.TestCase):
    """G1.4 as a test: the new export, with the year range widened through the parameter, in a child process.
    Phase 2 will replace the oracle folder and these targets on purpose."""

    def test_new_export_matches_oracle_within_memory_target(self):
        """§10.1 failure caught: the asserted behavior “new export matches oracle within memory target” regresses; Diego, who publishes the repaired cleaned CSV, could receive an incorrect result for that case."""
        targets = json.loads((REPO / "tests/fixtures/memory_targets.json").read_text())
        self.assertEqual(sha256_file(NEW_EXPORT_PATH), NEW_EXPORT_SHA256)
        with tempfile.TemporaryDirectory() as directory:
            _, peak = run_child([sys.executable, "-I", "-c", _NEW_EXPORT_DRIVER, str(SOURCE), str(NEW_EXPORT_PATH), directory])
            self.assertLessEqual(peak, targets["new_export_peak_bytes"])
            produced = sorted(p.name for p in Path(directory).iterdir())
            self.assertEqual(produced, ["cleaning_summary.csv", "possible_typos.csv",
                                        "tablea2_cleaned_parsefilter_repair.csv"])
            wanted = sorted(p.name for p in NEW_EXPORT_ORACLE.glob("*.csv"))
            self.assertEqual(produced, wanted)
            for name in wanted:
                self.assertEqual(sha256_file(Path(directory) / name), sha256_file(NEW_EXPORT_ORACLE / name), name)


_REAL_RUN = {}


def run_child(command):
    """Run `command` under `/usr/bin/time -l` as a child process; return (stdout, its peak footprint in bytes)."""
    done = subprocess.run(["/usr/bin/time", "-l", *command], capture_output=True, text=True, check=True)
    peak = re.search(r"^\s*(\d+)\s+peak memory footprint", done.stderr, re.MULTILINE)
    return done.stdout, int(peak.group(1))


def real_run():
    """One scratch run of the real file, shared by every real-file gate.

    The pipeline runs as a child process under `/usr/bin/time -l` (one at a time); its peak footprint
    comes from the child's own stderr, its counters from stdout, its repaired records from
    `--debug-records` JSONL. Outputs stay on disk and tests read only the columns they need; they are
    deleted in `tearDownModule`.
    """
    if _REAL_RUN:
        return _REAL_RUN
    scratch = tempfile.TemporaryDirectory()
    out = Path(scratch.name)
    verify = out / "verify.csv"
    stdout, peak = run_child([sys.executable, "-I", str(SOURCE), "--input", str(OLD_EXPORT_PATH),
                              "--output", str(out), "--debug-records", str(out / "records.jsonl"),
                              "--verify-log", str(verify)])
    metrics = {m.group(1): int(m.group(2)) for m in re.finditer(r"^([a-z0-9_]+) +(-?\d+)$", stdout, re.MULTILINE)}
    listed = re.search(r"^int64_columns_loaded_list (.*)$", stdout, re.MULTILINE).group(1)
    with open(out / "records.jsonl", encoding="utf-8") as fh:
        touched = [(r["repair"], r["start"], r["fields"]) for r in map(json.loads, fh)]
    _REAL_RUN.update(scratch=scratch, out=out, verify=verify, peak_footprint_bytes=peak, metrics=metrics,
                     int64_cols=listed.split(","), touched=touched)
    return _REAL_RUN


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def oracle_mismatches(out_dir, metrics, *, oracle=None):
    """Missing or hash-mismatched outputs and changed counters for the export oracle."""
    out_dir = Path(out_dir)
    if oracle is None:
        oracle = json.loads((REPO / "tests/fixtures/old_export_oracle.json").read_text())
    bad = [name for name, want in oracle["output_sha256"].items()
           if not (out_dir / name).is_file() or sha256_file(out_dir / name) != want]
    return bad + [key for key, want in oracle["counters"].items() if metrics.get(key) != want]


def verification_rows():
    with real_run()["verify"].open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def output_columns(name, columns=None):
    """The pipeline output `name` as pyarrow text (a quarter of the bytes of object str), reading only `columns` when given."""
    return pd.read_csv(_REAL_RUN["out"] / name, dtype="string[pyarrow]", keep_default_na=False, na_values=[],
                       usecols=columns)


def tearDownModule():
    scratch = _REAL_RUN.pop("scratch", None)
    _REAL_RUN.clear()
    if scratch is not None:
        scratch.cleanup()


if __name__ == "__main__":
    unittest.main()
