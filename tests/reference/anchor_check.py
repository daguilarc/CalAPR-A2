"""T0e comparator: bound checks on a cleaned CSV, computed from tablea2.csv and the output files only.

Reader: Diego, who publishes the cleaned CSV. Without these checks a wrong engine that never relocates stages, or
silently drops rows, passes every check that reads the engine's own output.
Standard library only; imports no engine module. Anchors come from the sibling anchors.py, loaded by path.

  python3 -I anchor_check.py TABLEA2 CLEANED_CSV [--changes CHANGES_CSV] [--cap-file CAP_CSV] [--bucket YEAR|date]

Exit code: 0 every check passes, 1 some check fails, 2 no failure but some check is pending.
--cap-file is the T0b-4 cap file (CSV with columns date_year, stage, cap_units). Checks that need it are PENDING
when it is not given and the changes file holds `granularity_subset` records.
--bucket date is a diagnostic: it buckets the output by date year instead of its YEAR column.
"""
import argparse
import csv
import importlib.util
import os
import sys
from collections import Counter

_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("t0e_anchors", os.path.join(_here, "anchors.py"))
A = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(A)

csv.field_size_limit(10**9)


def read_exempt(path):
    """C5: cells logged `date_interpreted` (action record_flagged) -> interpreted year (`destination_year`), keyed by
    (identity columns with NULL read as blank, stage, logged stage date). The output has no src column, so the
    identity columns plus stage and date locate the cell the log record names."""
    ex = {}
    if not path:
        return ex
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("action") == "record_flagged" and r.get("rule") == "date_interpreted":
                ex[(tuple(A.id_value(r.get(c, "")) for c in A.CELL_ID_COLS), r.get("stage"), r.get("stage_date", ""))] = \
                    A.date_year(r.get("destination_year", "") + "-01-01") if r.get("destination_year") else None
    return ex


def read_conflict_exempt(changes, tablea2):
    """C6-18: required-cell keys exempt from S_R. The log's stage_blanked records with rule
    `conflict_with_in_year_owner` or `conflict_all_off_year` whose stage_count differs from the kept owner's count
    (the owner is `related_src`, source row src, read from tablea2; a record with no owner is not exempt) are the
    cells the engine reports as a `conflicting_count` typo instead of keeping. Keyed like A.cell_key, with the
    logged date's year: identity columns (NULL read as blank), stage, date, count."""
    ex = set()
    if not changes or not tablea2:
        return ex
    with open(changes, newline="", encoding="utf-8") as f:
        recs = [r for r in csv.DictReader(f) if r.get("action") == "stage_blanked"
                and r.get("rule") in ("conflict_with_in_year_owner", "conflict_all_off_year") and r.get("related_src")]
    if not recs:
        return ex
    wanted = {int(r["related_src"]) for r in recs}
    f, header, ix, rows = A.read_records(tablea2)
    owner = {}
    for n, row in enumerate(rows, 1):
        if n in wanted:
            owner[n] = row
    f.close()
    ccol = {s: c for s, _, c in A.STAGES}
    for r in recs:
        orow = owner.get(int(r["related_src"]))
        if orow is None or len(orow) != len(header):
            continue
        k = A.count_of(r.get("stage_count"))
        if A.count_of(orow[ix[ccol[r["stage"]]]]) == k:
            continue
        dy = A.date_year(r.get("stage_date", ""))
        ex.add(A._h16("\x1f".join([A.id_value(r.get(c, "")) for c in A.CELL_ID_COLS]
                                  + [r["stage"], r["stage_date"], str(k), str(dy)])))
    return ex


def read_output(path, bucket, required_keys, exempt=None):
    """One pass over the cleaned CSV. Returns totals per bucketed (year, stage) of active-cell units, the row
    count, the cells of `required_keys` found (with YEAR == date year), and the number of active in-window cells
    whose date year differs from YEAR. An out-of-window cell logged `date_interpreted` (`exempt`) counts only if its
    interpreted year is outside the window (C5)."""
    exempt = exempt or {}
    f, header, ix, rows = A.read_records(path)
    out = Counter()
    n_rows = malformed = violations = out_of_window = 0
    found = set()
    for row in rows:
        n_rows += 1
        if len(row) != len(header):
            malformed += 1
            continue
        year = A.count_of(row[ix["YEAR"]])
        for stage, date, k, dy in A.active_cells(row, ix):
            key = year if bucket == "YEAR" else dy
            # Only in-window cells enter the totals, as in UB: out-of-window cells are reported, not bucketed.
            if dy in A.YEARS and key in A.YEARS:
                out[(key, stage)] += k
            elif dy not in A.YEARS:
                iy = exempt.get((tuple(A.id_value(row[ix[c]]) for c in A.CELL_ID_COLS), stage, date), "absent")
                if iy == "absent" or iy not in A.YEARS:
                    out_of_window += 1
            if dy in A.YEARS and dy != year:
                violations += 1
            ck = A.cell_key(row, ix, stage, date, k, year)
            if ck in required_keys:
                found.add(ck)
    f.close()
    return out, n_rows, malformed, found, violations, out_of_window


def read_changes(path):
    """Units per (date year, rule, stage) and record counts per rule, from the changes file."""
    units, records = Counter(), Counter()
    if not path:
        return units, records
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rule = r.get("rule", "")
            records[rule] += 1
            dy = A.date_year(r.get("stage_date", ""))
            if dy in A.YEARS and r.get("stage") in A.STAGE_NAMES:
                units[(dy, r["stage"], rule)] += A.count_of(r.get("stage_count"))
    return units, records


def read_cap_file(path):
    cap = {}
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            cap[(int(r["date_year"]), r["stage"])] = int(r["cap_units"])
    return cap


def run_checks(anchors, cleaned, changes=None, cap_path=None, bucket="YEAR", tablea2=None):
    """Returns a dict of results. Each check has status 'PASS', 'FAIL' or 'PENDING' and its failing items."""
    a = anchors
    out, n_rows, malformed, found, violations, oow = read_output(cleaned, bucket, a.required_keys, read_exempt(changes))
    ch_units, ch_records = read_changes(changes)
    cap = read_cap_file(cap_path) if cap_path else None
    res = {"bucket": bucket, "out": out, "rows": n_rows, "malformed_rows": malformed,
           "year_violations": violations, "out_of_window_cells": oow, "checks": {}}

    res["checks"]["ordering(T0e-1)"] = {"status": "FAIL" if A.ordering_failures(a) else "PASS",
                                        "items": A.ordering_failures(a)}
    res["checks"]["UB"] = _pairs(lambda p: out[p] > a.UB[p], lambda p: (out[p], a.UB[p]))
    res["checks"]["LB_certain"] = _pairs(lambda p: out[p] < a.LB_certain[p], lambda p: (out[p], a.LB_certain[p]))

    # add-back for LB_in: granularity_subset (capped at the T0b-4 cap), d1t (capped at the raw d1t units) and
    # R-2 same_filing_one_date merges (capped at the units at every date of the raw R-2 groups, a.r2_cap) and C6-11
    # duplicate_entry merges (capped at the units of the raw C6-11 groups, a.c611_cap)
    pending, items, addback = [], [], {}
    for p in A.PAIRS:
        gran = ch_units[(p[0], p[1], "granularity_subset")]
        d1t = min(ch_units[(p[0], p[1], "d1t")], a.d1t_cap[p])
        r2 = min(ch_units[(p[0], p[1], "same_filing_one_date")], a.r2_cap[p])
        c611 = min(ch_units[(p[0], p[1], "duplicate_entry")], a.c611_cap[p])
        if gran and cap is None:
            pending.append(p)
            continue
        addback[p] = (min(gran, cap.get(p, 0)) if gran else 0) + d1t + r2 + c611
        if out[p] + addback[p] < a.LB_in[p]:
            items.append((p, out[p], addback[p], a.LB_in[p]))
    status = "FAIL" if items else ("PENDING" if pending else "PASS")
    res["checks"]["LB_in+addback"] = {"status": status, "items": items, "pending_pairs": pending}

    cx = read_conflict_exempt(changes, tablea2)
    exempt_keys = {k for k in a.required_keys if k not in found and k in cx}
    res["exempt_c618"] = Counter(a.required_keys[k] for k in exempt_keys)
    miss = Counter(a.required_keys[k] for k in a.required_keys if k not in found and k not in exempt_keys)
    for kind, total in (("S_R", a.S_R_cells), ("S_Y", a.S_Y_cells)):
        res["checks"][kind] = {"status": "FAIL" if miss[kind] else "PASS",
                               "items": [("cells required", total, "missing", miss[kind])],
                               "exempt": res["exempt_c618"][kind]}
    removed = ch_records["granularity_subset"] + ch_records["d1t"] + min(ch_records["same_filing_one_date"],
                                                                         a.r2_rows_cap)
    need = a.LB_rows - removed
    res["checks"]["LB_rows"] = {"status": "FAIL" if n_rows < need else "PASS",
                                "items": [("output rows", n_rows, "need at least", need,
                                           "LB_rows", a.LB_rows, "changes records", removed)]}
    res["checks"]["no_out_of_window"] = {"status": "FAIL" if oow else "PASS",
                                         "items": [("active stage cells dated outside 2018-2025", oow)]}
    if malformed:
        res["checks"]["row_width"] = {"status": "FAIL", "items": [("malformed rows", malformed)]}
    return res


def _pairs(fails, show):
    items = [(p, *show(p)) for p in A.PAIRS if fails(p)]
    return {"status": "FAIL" if items else "PASS", "items": items}


def report(anchors, res):
    a = anchors
    print("bucket: %s | output rows %d | active in-window cells with date year != YEAR: %d | active out-of-window cells (not bucketed): %d"
          % (res["bucket"], res["rows"], res["year_violations"], res["out_of_window_cells"]))
    print("anchors: records %d, LB_rows %d, S_R cells %d (units %d), S_Y cells %d (units %d), d1t pairs %d"
          % (a.records, a.LB_rows, a.S_R_cells, sum(a.S_R.values()), a.S_Y_cells, sum(a.S_Y.values()), a.d1t_pairs))
    print("R-2 groups %d (rows removable %d, cap units %d): same filing, equal in every non-geocoder column but one stage date, PROJECT_NAME and NOTES; 2+ readable dates"
          % (a.r2_groups, a.r2_rows_cap, sum(a.r2_cap.values())))
    print("d1t key: (JURIS_NAME+CNTY_NAME upper, filing YEAR, compact STREET_ADDRESS, stage, count); two dates differing in exactly one character")
    print("year,stage,UB,LB_in,LB_certain,output")
    for p in A.PAIRS:
        print("%d,%s,%d,%d,%d,%d" % (p[0], p[1], a.UB[p], a.LB_in[p], a.LB_certain[p], res["out"][p]))
    for name, c in res["checks"].items():
        print("CHECK %-16s %s %s" % (name, c["status"], _brief(c)))
    st = [c["status"] for c in res["checks"].values()]
    return 1 if "FAIL" in st else (2 if "PENDING" in st else 0)


def _brief(c):
    if c["status"] == "PENDING":
        return "pairs awaiting the cap file: %d" % len(c.get("pending_pairs", []))
    ex = " exempt C6-18: %d" % c["exempt"] if "exempt" in c else ""
    if c["status"] == "PASS":
        return ex.strip()
    return "failing: %d %s%s" % (len(c["items"]), c["items"][:8], ex)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("tablea2")
    ap.add_argument("cleaned")
    ap.add_argument("--changes")
    ap.add_argument("--cap-file")
    ap.add_argument("--bucket", choices=("YEAR", "date"), default="YEAR")
    args = ap.parse_args(argv)
    anchors = A.compute_anchors(args.tablea2)
    res = run_checks(anchors, args.cleaned, args.changes, args.cap_file, args.bucket, args.tablea2)
    return report(anchors, res)


if __name__ == "__main__":
    sys.exit(main())
