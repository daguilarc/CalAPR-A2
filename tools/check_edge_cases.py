"""H: every edge case holds in a run. (`prefix` cases classify a tracking-id prefix for Rule 3 and name no record; H skips them
and does not count them.) For each record of data-cleanup/reference/edge_cases.json, the run publishes the
record's stage exactly as the edge case says (a record is a row named by its content, resolved against the input with the
cleaning script's `resolve_edge_cases`, so the checker and the run find the same rows): count 0 means the cell is not counted; a counted record counts in its
year; a running total (a record with `filed_count`) keeps its entered count in the year and logs the published count.
A `date-reading` case decides no count: the run holds it when the log flags its stage with the reading (the date as entered
and the date rule 2 reads). A `row-copy` case decides no count: the run holds it when the log removes the `removed` row as a
copy of the `kept` row (action `row_deduplicated`, `related_src` the kept row) and never removes the kept row.

What a run publishes for a record's stage is read from its verification log (`--verify-log`) and the input file, whose rows
are numbered as the script loads them (blank lines skipped; row 1 is the first data row under the header), after checking
that the log's identity fields for each row it uses match the input's row: a
stage counts unless the log blanks it or removes its row; a relocated stage counts in its destination year; a stage the
log does not touch counts its entered count in the filing year.

Run from the repo root:  python3 -E -P tools/check_edge_cases.py VERIFY_LOG [INPUT_CSV]   (exit 0: every case holds)
"""
import csv
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("cleaner", REPO / "data-cleanup/tablea2_parsefilter_repair.py")
cleaner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cleaner)
STAGE_COLS = {"entitlement": ("ENT_APPROVE_DT1", "NO_ENTITLEMENTS"), "permit": ("BP_ISSUE_DT1", "NO_BUILDING_PERMITS"),
              "completion": ("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS")}
REMOVED = {"row_removed", "row_deduplicated"}


class LogMismatch(Exception):
    """The verification log was not written from this input."""


def _int(value):
    try:
        return int(float(value))
    except ValueError:
        return 0


def input_rows(frame, records):
    """{row number: {column: text}} of the rows of `frame` (the script's own reading of the input, so blank lines are
    skipped as the script skips them) whose row number is in `records`. Row 1 is the first data row under the header."""
    columns = [*cleaner._LOG_IDENTITY, "YEAR", *(c for pair in STAGE_COLS.values() for c in pair)]
    return {src: {c: cleaner._text_raw(frame[c].iat[src - 1]) for c in columns} for src in sorted(records)}


def published(log_path, rows, records):
    """{(row, stage): (count, year)} the run publishes for `records` (rows from `input_rows`), {(row, stage):
    published count} of the running totals it logs, and {(row, stage): note} of the date readings it flags. Stops with LogMismatch when a logged row's identity fields differ
    from the input's row (a running-total record carries none, so it is not compared)."""
    csv.field_size_limit(10 ** 9)
    filed = {}
    for src, row in rows.items():
        for stage, (date, count) in STAGE_COLS.items():
            if row[date].strip() and _int(row[count]) > 0:
                filed[src, stage] = (_int(row[count]), cleaner._norm_key("YEAR", row["YEAR"]))
    out, totals, readings = dict(filed), {}, {}
    with open(log_path, newline="") as f:
        for r in csv.DictReader(f):
            src = int(r["src"])
            if src not in records:
                continue
            if r["action"] != "stage_count_published":
                for field in (*cleaner._LOG_IDENTITY, "YEAR"):
                    logged = r["filing_year"] if field == "YEAR" else r[field]
                    entered = rows[src][field]
                    if field == "YEAR":
                        logged, entered = cleaner._norm_key("YEAR", logged), cleaner._norm_key("YEAR", entered)
                    if logged != entered:
                        raise LogMismatch(f"the verification log is not from this input: row {src}, field "
                                          f"{'filing_year' if field == 'YEAR' else field}: log has {logged!r}, input has {entered!r}")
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
            if r["rule"] == "date_interpreted":
                readings[src, r["stage"]] = r["note"]
    return out, totals, readings


def row_copies(log_path, records):
    """{row: the row it is removed as a copy of} for the `records` the log removes with `row_deduplicated`; a row removed by
    another rule is mapped to None, so it never reads as the removal a `row-copy` case names."""
    csv.field_size_limit(10 ** 9)
    out = {}
    with open(log_path, newline="") as f:
        for r in csv.DictReader(f):
            src = int(r["src"])
            if src in records and r["action"] in REMOVED:
                out[src] = int(r["related_src"]) if r["rule"] == "malformed_apn_copy" and r["related_src"] else None
    return out


def main(log_path, input_path=REPO / "tablea2.csv"):
    frame = cleaner.load_records(input_path)
    cases = [c for c in cleaner.resolve_edge_cases(cleaner.load_edge_cases(), frame)
             if c["category"] != cleaner.PREFIX]  # a prefix case names no record, so there is nothing for a run to hold
    records = {r["src"] for c in cases for r in c["records"]}
    rows = input_rows(frame, records)
    del frame
    try:
        out, totals, readings = published(log_path, rows, records)
    except LogMismatch as stop:
        print(f"H: stopped: {stop}", file=sys.stderr)
        return 2
    failed = []
    copies = row_copies(log_path, records)
    for case in cases:
        if case["category"] == cleaner.ROW_COPY:
            by_role = {r["role"]: r["src"] for r in case["records"]}
            gone, kept = by_role["removed"], by_role["kept"]
            holds = (copies.get(gone) == kept) and kept not in copies
            if not holds:
                failed.append((case["id"], gone, "copy", f"row {gone} removed as a copy of row {kept}",
                               f"copy of {copies.get(gone)}, kept row removed: {kept in copies}", None))
            continue
        for r in case["records"]:
            key = r["src"], r["stage"]
            if case["category"] == cleaner.DATE_READING:
                if not readings.get(key, "").startswith(f"date_interpreted: {r['date_as_entered']} -> {r['interpreted_date']}"):
                    failed.append((case["id"], *key, f"{r['date_as_entered']} read as {r['interpreted_date']}", "no such flag", None))
                continue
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
