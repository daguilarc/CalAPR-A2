"""H: every edge case holds in a run. For each record of data-cleanup/reference/edge_cases.json, the run publishes the
record's stage exactly as the edge case says: count 0 means the cell is not counted; a counted record counts in its
year; a running total (a record with `filed_count`) keeps its entered count in the year and logs the published count.

What a run publishes for a record's stage is read from its verification log (`--verify-log`) and the input file: a
stage counts unless the log blanks it or removes its row; a relocated stage counts in its destination year; a stage the
log does not touch counts its entered count in the filing year.

Run from the repo root:  python3 -E -P tools/check_edge_cases.py VERIFY_LOG [INPUT_CSV]   (exit 0: every case holds)
"""
import csv
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STAGE_COLS = {"entitlement": ("ENT_APPROVE_DT1", "NO_ENTITLEMENTS"), "permit": ("BP_ISSUE_DT1", "NO_BUILDING_PERMITS"),
              "completion": ("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS")}
REMOVED = {"row_removed", "row_deduplicated"}


def _int(value):
    try:
        return int(float(value))
    except ValueError:
        return 0


def published(log_path, input_path, records):
    """{(src, stage): (count, year)} the run publishes for `records`, and {(src, stage): published count} of the
    running totals it logs."""
    csv.field_size_limit(10 ** 9)
    filed = {}
    with open(input_path, newline="") as f:
        rows = csv.reader(f)
        header = next(rows)
        at = {name: i for i, name in enumerate(header)}
        for src, row in enumerate(rows, 1):
            if src in records:
                for stage, (date, count) in STAGE_COLS.items():
                    if row[at[date]].strip() and _int(row[at[count]]) > 0:
                        filed[src, stage] = (_int(row[at[count]]), row[at["YEAR"]])
    out, totals = dict(filed), {}
    with open(log_path, newline="") as f:
        for r in csv.DictReader(f):
            src = int(r["src"])
            if src not in records:
                continue
            if r["action"] in REMOVED:
                for stage in STAGE_COLS:
                    if (src, stage) in out and out[src, stage][1] == filed.get((src, stage), (0, None))[1]:
                        out[src, stage] = (0, "")
            elif r["action"] == "stage_blanked":
                out[src, r["stage"]] = (0, "")
            elif r["action"] == "stage_relocated":
                out[src, r["stage"]] = (filed[src, r["stage"]][0], r["destination_year"])
            elif r["action"] == "stage_count_published":
                totals[src, r["stage"]] = _int(r["stage_count"])
    return out, totals


def main(log_path, input_path=REPO / "tablea2.csv"):
    cases = json.load(open(REPO / "data-cleanup/reference/edge_cases.json", encoding="utf-8"))["edge_cases"]
    records = {r["record"] for c in cases for r in c["records"]}
    out, totals = published(log_path, input_path, records)
    failed = []
    for case in cases:
        for r in case["records"]:
            key = r["record"], r["stage"]
            want = (r.get("filed_count", r["count"]), str(r.get("year", ""))) if r["count"] else (0, "")
            got = out.get(key, (0, ""))
            if got != want or ("filed_count" in r and totals.get(key) != r["count"]):
                failed.append((case["id"], *key, want, got, totals.get(key)))
    n = sum(len(c["records"]) for c in cases)
    print(f"H: {n - len(failed)} of {n} edge-case records hold across {len(cases)} edge cases")
    for f in failed[:40]:
        print("  FAIL edge case {} record {} {}: wants {} publishes {} (logged total {})".format(*f))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
