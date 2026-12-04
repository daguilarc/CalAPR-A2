"""Shipped checks for data-cleanup/reference/disambiguation_cases.json and its loader (T0d-1, T0d-2, T0d-4, T0d-5).

The loader reads only the JSON. The conversion from the notes CSV and the Riverside file, and the
checks that read archive/, live in archive/evidence-2026-11-25/t0d (not shipped).
"""
import collections
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
JSON_PATH = ROOT / "data-cleanup/reference/disambiguation_cases.json"
LOADER_PATH = ROOT / "data-cleanup/tablea2_parsefilter_repair.py"
CONCAT_SOURCE = "notes_concat_check/concat_ruling_applied.csv"

spec = importlib.util.spec_from_file_location("tablea2_parsefilter_repair", LOADER_PATH)
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)


def norm_addr(raw):
    """Lowercase, drop periods, keep the text before the first comma or 'unit'. 'n/a' gives None."""
    if raw.strip().lower() == "n/a":
        return None
    head = raw.replace("\n", " ").split(",")[0].lower().replace(".", "")
    head = head.split(" unit")[0]
    return " ".join(head.split())


def site_key(entry):
    addr = norm_addr(entry["case"]["street_address"])
    return addr if addr is not None else "apn " + entry["case"]["apn"]


def read_entries(path=JSON_PATH):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_pair_entries(path=JSON_PATH):
    """The entries `loader.load` returns: every kind but `count_from` and `each_row_counts` (read by
    `load_count_from` and `load_each_row_counts`)."""
    return [e for e in read_entries(path) if e["verdict"] not in ("count_from", "each_row_counts")]


def synthetic(verdict, apn, street):
    side = {
        "filing_year": "2021", "street_address": street, "apn": apn,
        "jurs_tracking_id": "SYN-" + apn, "project_name": "", "unit_cat": "SFD",
        "tenure": "Owner", "stage_date": "2021-03-01", "stage_count": "1", "notes": "",
    }
    return {
        "juris": "SYNTHETIC CITY", "stage": "completion", "case": side,
        "partner": dict(side, stage_date="2021-03-05"), "verdict": verdict,
        "reason": "synthetic late addition", "source": "test",
    }


class DisambiguationTest(unittest.TestCase):
    # Entries added after T0d, each group named by its own `source` field (F1, F1b, held verification 2026-11-30):
    # source substring -> (verdict, entries). The other entries are the T0d set counted below.
    LATER_SOURCES = {
        "held_verification/conv9.out": ("one_unit", 14),
        "held_verification/conv13.out": ("one_unit", 6),
        "held_verification/c628.out": ("two_units", 2),
        "f1b_cases/cases.txt": ("two_units", 2),
        "held_verification/c629.out": ("count_from", 13),
        "sonomanews.com": ("count_from", 4),
        "dev.pastilla.recreation.parks.lacity.gov": ("count_from", 1),
        "wakelandhdc.com/properties/la-sabila": ("each_row_counts", 2),
        "portal.assessor.lacounty.gov": ("count_from", 2),
        "records 371298, 314379": ("count_from", 1),
    }

    def test_t0d1_entry_counts(self):
        """T0d-1 (ruled per-stage): over the entries whose source is not a later addition, one_unit_concat_notes 117,
        two_units 114 (102 NOTES decisions expanded one entry per shared stage, plus the 12 earlier two-unit sites),
        project_unit_reconcile 2, one_unit 5 (Riverside). Derived independently by
        archive/evidence-2026-11-25/t0d/t0d1_counts.py. The later additions are counted per source in LATER_SOURCES,
        and every entry belongs to exactly one of the two groups. Failing state: any count differing."""
        entries = read_entries()
        later = lambda e: next((k for k in self.LATER_SOURCES if k in e["source"]), None)
        self.assertEqual(
            dict(collections.Counter(e["verdict"] for e in entries if later(e) is None)),
            {"one_unit_concat_notes": 117, "two_units": 114, "project_unit_reconcile": 2, "one_unit": 5},
        )
        got = collections.Counter((later(e), e["verdict"]) for e in entries if later(e) is not None)
        self.assertEqual(dict(got), {(key, verdict): n for key, (verdict, n) in self.LATER_SOURCES.items()})

    def test_t0d6b_stage_codes_map_to_stage_words(self):
        """T0d-6(b): an entry whose stage is BP matches a pair at the permit stage, ENT at entitlement, CO at
        completion. Failing state: a loader without the code mapping raises or fails to match."""
        expected = {"BP": "permit", "ENT": "entitlement", "CO": "completion"}
        with tempfile.TemporaryDirectory() as d:
            for code, word in expected.items():
                entry = synthetic("one_unit", "700000001", "7 CODE ST")
                entry["stage"] = code
                path = Path(d) / (code + ".json")
                path.write_text(json.dumps([entry]), encoding="utf-8")
                recs = loader.load(path)
                identity = loader.json_identity(entry["juris"], word, entry["case"], entry["partner"])
                self.assertEqual(recs[0]["identity"], identity, code)
                self.assertEqual(loader.verdict_for(recs, identity), ("one_unit", "case_file"), code)

    def test_t0d1_stage_words_are_canonical(self):
        """Item 6: stage is stored as entitlement, permit or completion, never a code."""
        stages = {e["stage"] for e in read_entries()}
        self.assertLessEqual(stages, {"entitlement", "permit", "completion"})

    def test_t0d2_two_unit_and_reconcile_sets(self):
        """T0d-2: the earlier two_units sites (J2 set and Riverside) are present; every other two_units entry comes from the NOTES decisions. A Riverside site with raw
        street 'n/a' is keyed by APN. The reconcile entries are the two Anaheim Kinney Way pairs."""
        entries = read_entries()
        twos = [e for e in entries if e["verdict"] == "two_units"]
        recon = [e for e in entries if e["verdict"] == "project_unit_reconcile"]
        want_two = {
            ("MAYWOOD", "4303 e 52nd st"),
            ("YUCAIPA", "34757 ave h"),
            ("PLACER COUNTY", "1940 rosemont ln"),
            ("LAKE COUNTY", "204 rainbow rd"),
            ("MENDOCINO COUNTY", "4429 hwy 175"),
            ("RIVERSIDE COUNTY", "28363 roan ranch rd"),
            ("RIVERSIDE COUNTY", "42542 highway 79"),
            ("RIVERSIDE COUNTY", "apn 323080072"),
            ("RIVERSIDE COUNTY", "apn 751080003"),
        }
        got_two = {(e["juris"], site_key(e)) for e in twos}
        got_recon = {(e["juris"], site_key(e)) for e in recon}
        self.assertLessEqual(want_two, got_two)
        # Every other two_units entry comes from a NOTES decision (concat_ruling_applied.csv), none from elsewhere.
        others = [e for e in twos if (e["juris"], site_key(e)) not in want_two]
        self.assertTrue(others)
        # the NOTES decisions, plus the two_units entries added later (each under its own source field)
        later_two = {k for k, (verdict, _) in self.LATER_SOURCES.items() if verdict == "two_units"}
        self.assertTrue(all(CONCAT_SOURCE in e["source"] or any(k in e["source"] for k in later_two) for e in others))
        self.assertIn(CONCAT_SOURCE, {e["source"] for e in others})
        self.assertEqual(len(recon), 2)
        self.assertEqual(
            got_recon,
            {("ANAHEIM", "661-685 s kinney way"), ("ANAHEIM", "662-686 s kinney way")},
        )

    def test_t0d4_late_additions_change_the_verdict(self):
        """T0d-4: appended one_unit and two_units entries change the verdict with no code change; removing
        them restores the default (no verdict)."""
        base = read_pair_entries()
        add = [synthetic("one_unit", "900000001", "1 TEST ST"), synthetic("two_units", "900000002", "2 TEST ST")]
        ident = lambda e: loader.json_identity(e["juris"], e["stage"], e["case"], e["partner"])
        with tempfile.TemporaryDirectory() as d:
            late = Path(d) / "late.json"
            late.write_text(json.dumps(base + add, indent=2), encoding="utf-8")
            base_path = Path(d) / "base.json"
            base_path.write_text(json.dumps(base, indent=2), encoding="utf-8")
            recs_late = loader.load(late)
            recs_base = loader.load(base_path)
        self.assertEqual(len(recs_base), len(base))
        self.assertEqual(len(recs_late), len(base) + 2)
        self.assertEqual(loader.verdict_for(recs_late, ident(add[0])), ("one_unit", "case_file"))
        self.assertEqual(loader.verdict_for(recs_late, ident(add[1])), ("two_units", "case_file"))
        self.assertIsNone(loader.verdict_for(recs_base, ident(add[0])))

    def test_t0d5_exact_and_reversed_duplicates_collapse_conflicts_raise(self):
        """T0d-5: an exact copy and a reversed copy (same unordered sides, same verdict) collapse. Two entries
        with the same sides and different verdicts raise, naming both verdicts."""
        base = read_pair_entries()
        exact = list(base) + [base[0]]
        reversed_copy = list(base) + [dict(base[0], case=base[0]["partner"], partner=base[0]["case"])]
        with tempfile.TemporaryDirectory() as d:
            paths = {}
            for name, obj in (("exact", exact), ("reversed", reversed_copy)):
                paths[name] = Path(d) / (name + ".json")
                paths[name].write_text(json.dumps(obj, indent=2), encoding="utf-8")
            self.assertEqual(len(loader.load(paths["exact"])), len(base))
            self.assertEqual(len(loader.load(paths["reversed"])), len(base))
            flipped = dict(base[0])
            flipped["verdict"] = "two_units" if base[0]["verdict"] != "two_units" else "one_unit"
            conflict = Path(d) / "conflict.json"
            conflict.write_text(json.dumps(list(base) + [flipped], indent=2), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                loader.load(conflict)
        message = str(ctx.exception)
        self.assertIn(base[0]["verdict"], message)
        self.assertIn(flipped["verdict"], message)


if __name__ == "__main__":
    unittest.main()
