"""Checks T0f-1 and T0f-2 for tests/reference/stage_rules_reference.py (and the slice form of T0f-3).

The reference is loaded by path, never imported by name, so a deliberately broken copy can be loaded
the same way.  Fixtures are small frames; every expected figure below was derived by hand from the
proposal's T3/T4 statements before the reference was run on them.
"""
import ast
import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REF_PATH = os.path.join(HERE, "reference", "stage_rules_reference.py")
STDLIB = set(sys.stdlib_module_names)

COLS = ("JURIS_NAME CNTY_NAME YEAR PRIOR_APN APN STREET_ADDRESS PROJECT_NAME JURS_TRACKING_ID UNIT_CAT TENURE "
        "ENT_APPROVE_DT1 NO_ENTITLEMENTS BP_ISSUE_DT1 NO_BUILDING_PERMITS CO_ISSUE_DT1 NO_OTHER_FORMS_OF_READINESS "
        "NOTES LATITUDE LONGITUDE STD_ADDRESS SCORE").split()


def load_reference(path=REF_PATH, name="stage_rules_reference_under_test"):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def load_reference_text(text, name):
    mod = type(sys)(name)
    mod.__file__ = REF_PATH
    sys.modules[name] = mod
    exec(compile(text, REF_PATH, "exec"), mod.__dict__)
    return mod


def imported_modules(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mods.append(("." * node.level) + (node.module or "").split(".")[0])
    return mods


def mk(src, year, trk="", addr="", apn="", proj="", cat="SFD", ten="Owner", ent=None, bp=None, co=None,
       notes="", lat="", lon="", score="", juris="TESTVILLE"):
    """One frame row; ent/bp/co are (date, count) or None."""
    r = {c: "" for c in COLS}
    r.update(JURIS_NAME=juris, CNTY_NAME="Test", YEAR=str(year), APN=apn, STREET_ADDRESS=addr,
             PROJECT_NAME=proj, JURS_TRACKING_ID=trk, UNIT_CAT=cat, TENURE=ten, NOTES=notes,
             LATITUDE=lat, LONGITUDE=lon, SCORE=score)
    for (dcol, ccol), v in ((("ENT_APPROVE_DT1", "NO_ENTITLEMENTS"), ent),
                            (("BP_ISSUE_DT1", "NO_BUILDING_PERMITS"), bp),
                            (("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS"), co)):
        if v is not None:
            r[dcol], r[ccol] = v[0], str(v[1])
        else:
            r[ccol] = "0"
    r["src"] = src
    return r


def entry(ref, a, b, stage, verdict):
    """A disambiguation entry for two frame rows, built from their raw values."""
    dc, cc = ref.STAGE_COLS[stage]

    def side(r):
        return {"filing_year": r["YEAR"], "street_address": r["STREET_ADDRESS"], "apn": r["APN"],
                "jurs_tracking_id": r["JURS_TRACKING_ID"], "project_name": r["PROJECT_NAME"],
                "unit_cat": r["UNIT_CAT"], "tenure": r["TENURE"], "stage_date": r[dc],
                "stage_count": r[cc], "notes": r["NOTES"]}
    return {"juris": a["JURIS_NAME"], "stage": stage, "case": side(a), "partner": side(b), "verdict": verdict}


def determined_units(ref, R):
    """Counted units plus the units of undetermined groups whose destination year is certain."""
    cnt, groups = ref.counted_units(R)
    out = dict(cnt)
    for g in groups:
        for stage, years, lo, hi in g["stage_units"]:
            if lo == hi and len(years) == 1:
                k = (next(iter(years)), stage)
                out[k] = out.get(k, 0) + lo
    return {k: v for k, v in out.items() if v}


def fixtures(ref):
    """name -> dict(rows, entries, expect {(year, stage): units} or None, cells {(src, stage): outcome},
    row_outcomes {src: outcome}, typos [(src, column)], notes {(src, stage): substring}, p7 'on'|'off')."""
    F = {}
    P, E, C = "permit", "entitlement", "completion"

    def add(name, rows, expect, entries=(), cells=None, row_outcomes=None, note="", typos=None, notes=None,
            p7="off"):
        F[name] = dict(rows=rows, entries=list(entries), expect=expect, cells=cells or {},
                       row_outcomes=row_outcomes or {}, note=note, typos=typos, notes=notes or {}, p7=p7)

    # ---- T3 row level -------------------------------------------------------------------------
    same3 = [mk(i, 2021, trk="B21-1001", addr="10 OAK ST", apn="123-456-789", bp=("2021-05-01", 1)) for i in (1, 2, 3)]
    add("T3-1a identical permit rows", same3, {(2021, P): 1},
        cells={(1, P): "kept", (2, P): "deduplicated", (3, P): "deduplicated"},
        row_outcomes={1: "kept", 2: "deduplicated", 3: "deduplicated"})
    unl = [mk(i, 2021, apn="123-456-789", bp=("2021-05-01", 1)) for i in (1, 2, 3)]
    add("T3-1b identical unlabeled rows", unl, {(2021, P): 3},
        row_outcomes={i: "flagged:unlabeled_identical_row" for i in (1, 2, 3)})
    riv = []
    n = 0
    for combo, size in (("2021-03-01", 18), ("2021-04-01", 2), ("2021-05-01", 1)):
        for _ in range(size):
            n += 1
            riv.append(mk(n, 2021, addr="N/A", apn="480010038", co=(combo, 1)))
    add("T3-2 Riverside shape 18/2/1", riv, {(2021, C): 21},
        row_outcomes={i + 1: "flagged:unlabeled_identical_row" for i in range(20)},
        note="proposal T3-2 says 21 flagged; R3 flags identical rows only, the singleton has no identical row")
    r31 = [mk(1, 2021, trk="B21-2001", addr="20 ELM ST", bp=("2021-06-01", 1), lat="34.1", lon="-118.1"),
           mk(2, 2021, trk="B21-2001", addr="20 ELM ST", bp=("2021-06-01", 1), lat="34.2", lon="-118.2"),
           mk(3, 2021, trk="B21-2002", addr="30 ELM ST", bp=("2021-06-01", 1), score="90"),
           mk(4, 2021, trk="B21-2002", addr="30 ELM ST", bp=("2021-06-01", 1), score="95")]
    add("T3-3 R-1 geocoder-only differences", r31, {(2021, P): 2},
        row_outcomes={1: "kept", 2: "deduplicated", 3: "kept", 4: "deduplicated"})
    base = dict(trk="B21-3001", addr="40 PINE ST", apn="555-111-222")
    add("T3-4a one date differs, no other filing",
        [mk(1, 2021, ent=("2021-01-10", 1), bp=("2021-03-01", 1), **base),
         mk(2, 2021, ent=("2021-01-10", 1), bp=("2021-09-15", 1), **base)],
        {(2021, E): 1, (2021, P): 1},
        row_outcomes={1: "kept", 2: "deduplicated"})
    add("T3-4b other filing shows two records",
        [mk(1, 2021, ent=("2021-01-10", 1), bp=("2021-03-01", 1), **base),
         mk(2, 2021, ent=("2021-01-10", 1), bp=("2021-09-15", 1), **base),
         mk(3, 2022, ent=("2021-01-10", 1), bp=("2021-03-01", 1), **base),
         mk(4, 2022, ent=("2021-01-10", 1), bp=("2021-09-15", 1), **base)],
        {(2021, E): 2, (2021, P): 2},
        note="the 2022 copies are off-year copies of in-year cells (owned_elsewhere)")
    a42 = mk(1, 2021, ent=("2021-01-10", 1), bp=("2021-03-01", 1), **base)
    b42 = mk(2, 2021, ent=("2021-01-10", 1), bp=("2021-09-15", 1), **base)
    add("T3-4c two_units entry", [a42, b42], {(2021, E): 2, (2021, P): 2},
        entries=[entry(ref, a42, b42, P, "two_units")])
    add("T3-5 R4 two dates differ",
        [mk(1, 2021, ent=("2021-01-10", 1), bp=("2021-03-01", 1), **base),
         mk(2, 2021, ent=("2021-02-10", 1), bp=("2021-09-15", 1), **base)],
        {(2021, E): 2, (2021, P): 2})
    add("T3-6 shared cell, two other dates differ",
        [mk(1, 2021, ent=("2021-01-10", 1), bp=("2021-03-01", 1), co=("2021-08-01", 1), **base),
         mk(2, 2021, ent=("2021-01-10", 1), bp=("2021-04-01", 1), co=("2021-09-01", 1), **base)],
        {(2021, E): 2, (2021, P): 2, (2021, C): 2})
    b7 = dict(trk="B21-7001", addr="70 BIRCH ST", apn="777-111-222")
    add("T3-7i D1t both in-year (filing 2021)",
        [mk(1, 2021, bp=("2021-03-04", 1), **b7), mk(2, 2021, bp=("2021-03-05", 1), **b7)],
        {(2021, P): 1}, cells={(1, P): "kept"}, row_outcomes={1: "kept", 2: "deduplicated"})
    add("T3-7ii D1t both off-year (filing 2022): first copy",
        [mk(1, 2022, bp=("2021-03-04", 1), **b7), mk(2, 2022, bp=("2021-03-05", 1), **b7)],
        {(2021, P): 1}, cells={(1, P): "relocated:2021"}, row_outcomes={2: "deduplicated"})
    add("T3-7iii D1t year-digit pair, in-year wins",
        [mk(1, 2023, bp=("2022-09-23", 1), **b7), mk(2, 2023, bp=("2023-09-23", 1), **b7)],
        {(2023, P): 1}, cells={(2, P): "kept"})
    # Revision 16: D1t is subject to R-2's evidence-of-two exception.  Another filing holds both dates
    # as two records (one per date): two units.  Rows 3 and 4 are off-year copies of in-year cells.
    add("T3-7iv D1t evidence of two (other filing shows two records)",
        [mk(1, 2021, bp=("2021-03-04", 1), **b7), mk(2, 2021, bp=("2021-03-05", 1), **b7),
         mk(3, 2022, bp=("2021-03-04", 1), **b7), mk(4, 2022, bp=("2021-03-05", 1), **b7)],
        {(2021, P): 2}, cells={(1, P): "kept", (2, P): "kept", (3, P): "blanked", (4, P): "blanked"},
        row_outcomes={1: "kept", 2: "kept"})
    # Revision 15: other filings agree with each date separately, no filing shows two records: one unit;
    # the survivor order applies.  Both dates are in-year, so the first copy survives.
    add("T3-7v D1t both dates agreed by different filings: one unit, first copy",
        [mk(1, 2021, bp=("2021-03-04", 1), **b7), mk(2, 2021, bp=("2021-03-05", 1), **b7),
         mk(3, 2022, bp=("2021-03-04", 1), **b7), mk(4, 2023, bp=("2021-03-05", 1), **b7)],
        {(2021, P): 1}, cells={(1, P): "kept", (3, P): "blanked", (4, P): "blanked"},
        row_outcomes={1: "kept", 2: "deduplicated"})
    # Same case without a date one character apart (R-2): both dates agreed, only 2021-06-01 is in-year,
    # so the in-year date survives although it is the second copy.
    add("T3-4d R-2 both dates agreed by different filings: in-year date survives",
        [mk(1, 2021, bp=("2020-05-01", 1), **base), mk(2, 2021, bp=("2021-06-01", 1), **base),
         mk(3, 2022, bp=("2020-05-01", 1), **base), mk(4, 2023, bp=("2021-06-01", 1), **base)],
        {(2021, P): 1}, cells={(2, P): "kept", (1, P): "deduplicated", (3, P): "blanked", (4, P): "blanked"},
        row_outcomes={1: "deduplicated", 2: "kept"})
    # Copies row (Revision 15): the intact row survives, the missing or malformed field is logged.
    add("T3-8a Hemet malformed APN copy",
        [mk(1, 2025, trk="SFR", proj="B2404-095", apn="22197", addr="5343 AMARYLLIS ST.", bp=("2025-02-01", 1)),
         mk(2, 2025, trk="SFR", proj="B2404-095", apn="460-410-004", addr="5343 AMARYLLIS ST.", bp=("2025-02-01", 1))],
        {(2025, P): 1}, row_outcomes={1: "deduplicated", 2: "kept"}, typos=[(1, "APN")])
    add("T3-8b blank-id copy",
        [mk(1, 2021, trk="B21-8001", addr="80 CEDAR ST", bp=("2021-05-01", 1), score="90"),
         mk(2, 2021, trk="", addr="80 CEDAR ST", bp=("2021-05-01", 1), score="91")],
        {(2021, P): 1}, row_outcomes={1: "kept", 2: "deduplicated"}, typos=[(2, "JURS_TRACKING_ID")])
    add("T3-8c blank-NOTES copy (J2: notes on one side only deduplicate)",
        [mk(1, 2021, trk="B21-8003", addr="82 CEDAR ST", bp=("2021-05-01", 1), notes="NEW ADU"),
         mk(2, 2021, trk="B21-8003", addr="82 CEDAR ST", bp=("2021-05-01", 1), notes="")],
        {(2021, P): 1}, row_outcomes={1: "kept", 2: "deduplicated"}, typos=[(2, "NOTES")])
    add("T3-8d blank id beside two intact ids: gap",
        [mk(1, 2021, trk="B21-8004", addr="84 CEDAR ST", bp=("2021-05-01", 1)),
         mk(2, 2021, trk="B21-8005", addr="84 CEDAR ST", bp=("2021-05-01", 1)),
         mk(3, 2021, trk="", addr="84 CEDAR ST", bp=("2021-05-01", 1))],
        None, row_outcomes={3: "undetermined"},
        cells={(3, P): "undetermined:G_COPY_MULTIPLE_INTACT"}, typos=[],
        note="units are open (2 or 3): the text names no intact row for the copy")
    add("T3-8e damaged APN copy",
        [mk(1, 2021, trk="B21-8006", addr="86 CEDAR ST", apn="460-410-004", bp=("2021-05-01", 1)),
         mk(2, 2021, trk="B21-8006", addr="86 CEDAR ST", apn="TBDLOT4", bp=("2021-05-01", 1))],
        {(2021, P): 1}, row_outcomes={1: "kept", 2: "deduplicated"}, typos=[(2, "APN")])
    add("T3-9 counts differ, dates equal",
        [mk(1, 2021, trk="B21-9001", addr="90 FIR ST", bp=("2021-05-01", 1)),
         mk(2, 2021, trk="B21-9001", addr="90 FIR ST", bp=("2021-05-01", 2)),
         mk(3, 2021, trk="B21-9002", addr="91 FIR ST", bp=("2021-05-01", 1))],
        {(2021, P): 4},
        row_outcomes={1: "flagged:same_filing_count_differs", 2: "flagged:same_filing_count_differs", 3: "kept"})
    n1 = mk(1, 2021, trk="B21-1010", addr="100 ASH ST", bp=("2021-05-01", 1), notes="NEW ADU 300 SF")
    n2 = mk(2, 2021, trk="B21-1010", addr="100 ASH ST", bp=("2021-05-01", 1), notes="NEW ADU 300 SQ FT")
    n3 = mk(3, 2021, trk="B21-1011", addr="101 ASH ST", bp=("2021-05-01", 1), notes="ADU front")
    n4 = mk(4, 2021, trk="B21-1011", addr="101 ASH ST", bp=("2021-05-01", 1), notes="ADU rear")
    add("T3-10 differing NOTES: one merge entry, one none",
        [n1, n2, n3, n4], {(2021, P): 3},
        entries=[entry(ref, n1, n2, P, "one_unit_concat_notes")],
        cells={(2, P): "deduplicated", (3, P): "kept", (4, P): "kept"})

    # ---- T4 cell level ------------------------------------------------------------------------
    u = dict(addr="200 MAPLE ST", apn="888-111-222")
    add("T4-1 J1 earliest in window",
        [mk(1, 2020, trk="B19-4001", bp=("2019-05-01", 1), **u), mk(2, 2021, trk="B19-4001", bp=("2019-06-01", 1), **u)],
        {(2019, P): 1}, cells={(1, P): "relocated:2019", (2, P): "blanked"})
    add("T4-2 J1 earliest out of window",
        [mk(1, 2018, trk="B16-4002", bp=("2016-01-01", 1), **u), mk(2, 2020, trk="B16-4002", bp=("2019-02-01", 1), **u)],
        {(2019, P): 1}, cells={(1, P): "blanked", (2, P): "relocated:2019"})
    add("T4-3 J1 both out of window",
        [mk(1, 2018, trk="B16-4003", ent=("2016-03-01", 1), bp=("2018-03-01", 1), **u),
         mk(2, 2019, trk="B16-4003", ent=("2017-03-01", 1), **u)],
        {(2018, P): 1}, cells={(1, E): "blanked", (2, E): "blanked", (1, P): "kept"},
        row_outcomes={1: "kept", 2: "removed"})
    add("T4-4a same-filing conflict, other filing decides",
        [mk(1, 2020, trk="B19-4004", ent=("2019-05-01", 1), **u), mk(2, 2020, trk="B19-4004", ent=("2019-06-01", 1), **u),
         mk(3, 2021, trk="B19-4004", ent=("2019-06-01", 1), **u)],
        {(2019, E): 1}, cells={(2, E): "relocated:2019", (3, E): "blanked"}, row_outcomes={1: "deduplicated"},
        note="proposal T4-4: counted once, dated 2019-06-01 (the 2020 copy of 2019-06-01 relocates, the 2021 copy is blanked)")
    add("T4-4b same-filing conflict, no other filing",
        [mk(1, 2020, trk="B19-4005", ent=("2019-05-01", 1), **u), mk(2, 2020, trk="B19-4005", ent=("2019-06-01", 1), **u)],
        {(2019, E): 1}, cells={(1, E): "relocated:2019"}, row_outcomes={2: "deduplicated"},
        notes={(1, E): "missing_fact=which date is true"})
    # P6 rule 5 with a same-filing conflict the rows do not merge at P5 (NOTES differ too): survivor order.
    add("T4-4c rule 5 same-filing conflict, other filing decides the copy",
        [mk(1, 2020, trk="B19-4011", ent=("2019-05-01", 1), notes="note one", **u),
         mk(2, 2020, trk="B19-4011", ent=("2019-06-01", 1), notes="note two", **u),
         mk(3, 2021, trk="B19-4011", ent=("2019-06-01", 1), notes="note two", **u)],
        {(2019, E): 1}, cells={(2, E): "relocated:2019", (1, E): "blanked", (3, E): "blanked"})
    add("T4-4d rule 5 same-filing conflict, no other filing: first copy",
        [mk(1, 2020, trk="B19-4012", ent=("2019-05-01", 1), notes="note one", **u),
         mk(2, 2020, trk="B19-4012", ent=("2019-06-01", 1), notes="note two", **u)],
        {(2019, E): 1}, cells={(1, E): "relocated:2019", (2, E): "blanked"},
        notes={(1, E): "missing_fact=which date is true"})
    add("T4-5 in-year owner, off-year other values blanked",
        [mk(1, 2020, trk="B19-4006", ent=("2020-02-01", 1), **u), mk(2, 2021, trk="B19-4006", ent=("2019-07-01", 1), **u),
         mk(3, 2022, trk="B19-4006", ent=("2019-08-01", 1), **u)],
        {(2020, E): 1}, cells={(1, E): "kept", (2, E): "blanked", (3, E): "blanked"})
    add("T4-6 2017 entitlement and 2018 permit in filing 2018",
        [mk(1, 2018, trk="B18-4007", ent=("2017-05-01", 1), bp=("2018-03-01", 1), **u)],
        {(2018, P): 1}, cells={(1, E): "blanked", (1, P): "kept"}, row_outcomes={1: "kept"})
    add("T4-7 in-year permit, off-year entitlement relocates",
        [mk(1, 2021, trk="B21-4008", ent=("2020-05-01", 1), bp=("2021-03-01", 1), **u)],
        {(2020, E): 1, (2021, P): 1}, cells={(1, E): "relocated:2020", (1, P): "kept"})
    add("T4-8 stale carrier in three later filings",
        [mk(1, 2020, trk="B19-4009", ent=("2019-03-01", 1), **u), mk(2, 2021, trk="B19-4009", ent=("2019-03-01", 1), **u),
         mk(3, 2022, trk="B19-4009", ent=("2019-03-01", 1), **u)],
        {(2019, E): 1}, cells={(1, E): "relocated:2019", (2, E): "blanked", (3, E): "blanked"})
    add("T4-9 Chino two addresses one permit id",
        [mk(1, 2023, trk="n/a", proj="B22-0591", addr="4841 GETTYSBURG AVE", apn="1016421170000", cat="ADU",
            bp=("2023-09-05", 1)),
         mk(2, 2025, trk="99999", proj="B22-0591", addr="12683 RUSSELL AVE", apn="1016421170000", cat="ADU",
            ent=("2023-09-05", 1), bp=("2023-09-05", 1), co=("2025-01-14", 1))],
        {(2023, P): 2, (2023, E): 1, (2025, C): 1},
        cells={(1, P): "kept", (2, P): "relocated:2023", (2, E): "relocated:2023", (2, C): "kept"})
    add("T4-10 several in-year owners",
        [mk(1, 2020, trk="B20-4010", bp=("2020-03-01", 1), **u), mk(2, 2021, trk="B20-4010", bp=("2021-02-01", 1), **u)],
        {(2020, P): 1, (2021, P): 1},
        cells={(1, P): "flagged:several_in_year_owners", (2, P): "flagged:several_in_year_owners"})
    add("T4-11a undated with dated twin",
        [mk(1, 2024, trk="B2411-121", addr="300 LAKE ST", apn="333-111-222", ent=("2024-11-06", 2)),
         mk(2, 2025, trk="B2411-121", addr="300 LAKE ST", apn="333-111-222", ent=("", 2), bp=("2025-02-01", 1))],
        {(2024, E): 2, (2025, P): 1}, cells={(2, E): "deduplicated", (1, E): "kept", (2, P): "kept"})
    add("T4-11b undated without twin",
        [mk(1, 2025, trk="B2411-122", addr="301 LAKE ST", apn="333-111-223", ent=("2025-01-05", 1), bp=("", 1))],
        {(2025, E): 1, (2025, P): 1}, cells={(1, P): "flagged:undated_counted_in_filing_year"})
    # T4-13 mutant fixtures (stated totals)
    add("T4-13 M2 one in-year cell", [mk(1, 2021, trk="B21-4020", bp=("2021-03-01", 1), **u)], {(2021, P): 1})
    add("T4-13 M3 in-year plus off-year copy",
        [mk(1, 2021, trk="B21-4021", bp=("2021-03-01", 1), **u), mk(2, 2022, trk="B21-4021", bp=("2021-03-01", 1), **u)],
        {(2021, P): 1}, cells={(2, P): "blanked"})
    add("T4-13 M4 in-year plus off-year other value",
        [mk(1, 2021, trk="B21-4022", bp=("2021-03-01", 1), **u), mk(2, 2022, trk="B21-4022", bp=("2021-07-01", 1), **u)],
        {(2021, P): 1}, cells={(2, P): "blanked"})
    add("T4-13 M6 2017 entitlement plus 2018 permit",
        [mk(1, 2018, trk="B18-4023", ent=("2017-05-01", 3), bp=("2018-03-01", 1), **u)],
        {(2018, P): 1}, cells={(1, E): "blanked"})
    add("T4-13 M8 NEAR pair, off-year copy in two filings",
        [mk(1, 2021, trk="B20-4024", ent=("2020-05-01", 1), cat="SFD", **u),
         mk(2, 2022, trk="B20-4024", ent=("2020-05-01", 1), cat="ADU", **u)],
        {(2020, E): 1}, cells={(1, E): "relocated:2020", (2, E): "blanked"},
        note="Revision 15: the earliest filing's copy relocates")
    add("T4-13 M8b NEAR pair, earliest filing is the later row",
        [mk(1, 2022, trk="B20-4026", ent=("2020-05-01", 1), cat="ADU", **u),
         mk(2, 2021, trk="B20-4026", ent=("2020-05-01", 1), cat="SFD", **u)],
        {(2020, E): 1}, cells={(2, E): "relocated:2020", (1, E): "blanked"})
    add("T4-13 M9 one off-year cell", [mk(1, 2021, trk="B20-4025", ent=("2020-05-01", 1), **u)],
        {(2020, E): 1}, cells={(1, E): "relocated:2020"})
    add("T4-13 M10 filing year 2017",
        [mk(1, 2017, trk="B19-4026", bp=("2019-03-01", 1), **u)], {}, row_outcomes={1: "removed"})
    # ---- P7 / R7 (openspec rulings table R7 row; shapes of proposal T5-1..T5-5) --------------------------
    d7 = "2021-03-01"

    def units(n, first_src, street="OAK GROVE RD", proj="OAK GROVE 1", fy=2021, d=d7, **kw):
        return [mk(first_src + i, fy, addr="%d %s" % (100 + 2 * i, street) if street else "", proj=proj,
                   bp=(d, 1), **kw) for i in range(n)]

    blank6 = {(k, P): "blanked" for k in range(2, 8)}
    add("R7-1 project row 10 (2022) over six unit rows (2021), linked by PROJECT_NAME",
        [mk(1, 2022, proj="OAK GROVE 1", bp=(d7, 10))] + units(6, 2), {(2021, P): 10},
        cells={**blank6, (1, P): "relocated:2021"}, p7="on")
    add("R7-1 control: P7 off counts both forms", [mk(1, 2022, proj="OAK GROVE 1", bp=(d7, 10))] + units(6, 2),
        {(2021, P): 16}, p7="off")
    add("R7-2a ten unit rows against project row 10: tie goes to the in-year filing",
        [mk(1, 2022, proj="OAK GROVE 1", bp=(d7, 10))] + units(10, 2), {(2021, P): 10},
        cells={(1, P): "blanked", (2, P): "kept"}, p7="on")
    add("R7-2b twelve unit rows against project row 10: larger total kept, flagged",
        [mk(1, 2022, proj="OAK GROVE 1", bp=(d7, 10))] + units(12, 2), {(2021, P): 12},
        cells={(1, P): "blanked", (2, P): "flagged:granularity_unit_sum_exceeds_project"}, p7="on")
    add("R7-3 project row and unit rows in one filing: all counted (across filings only)",
        [mk(1, 2021, proj="OAK GROVE 1", bp=(d7, 10))] + units(6, 2), {(2021, P): 16}, p7="on")
    add("R7-4 same stage, different date: all counted",
        [mk(1, 2022, proj="OAK GROVE 1", bp=("2021-04-01", 10))] + units(6, 2), {(2021, P): 16}, p7="on")
    add("R7-5a address range 661-685 links 663 and 665, not 687",
        [mk(1, 2022, addr="661-685 S KINNEY WAY", bp=(d7, 10)),
         mk(2, 2021, addr="663 S KINNEY WAY", bp=(d7, 1)), mk(3, 2021, addr="665 S KINNEY WAY", bp=(d7, 1)),
         mk(4, 2021, addr="687 S KINNEY WAY", bp=(d7, 1))],
        {(2021, P): 11}, cells={(1, P): "relocated:2021", (2, P): "blanked", (3, P): "blanked", (4, P): "kept"},
        p7="on")
    add("R7-5b address list 12&14 links 12 and 14, not 16",
        [mk(1, 2022, addr="12&14 MAIN ST", bp=(d7, 3)),
         mk(2, 2021, addr="12 MAIN ST", bp=(d7, 1)), mk(3, 2021, addr="14 MAIN ST", bp=(d7, 1)),
         mk(4, 2021, addr="16 MAIN ST", bp=(d7, 1))],
        {(2021, P): 4}, cells={(1, P): "relocated:2021", (2, P): "blanked", (3, P): "blanked", (4, P): "kept"},
        p7="on")
    add("R7-6 shared project number (unit rows show it on two addresses, project row on none)",
        [mk(1, 2022, trk="P22-5000", bp=(d7, 4)),
         mk(2, 2021, trk="P22-5000", addr="11 A ST", bp=(d7, 1)),
         mk(3, 2021, trk="P22-5000", addr="13 B ST", bp=(d7, 1))],
        {(2021, P): 4}, cells={(1, P): "relocated:2021", (2, P): "blanked", (3, P): "blanked"}, p7="on")
    add("R7-7a shared parcel corroborated by the same street name links",
        [mk(1, 2022, addr="200 BIRCH ST", apn="111-222-333", bp=(d7, 3)),
         mk(2, 2021, addr="202 BIRCH ST", apn="111-222-333", bp=(d7, 1)),
         mk(3, 2021, addr="204 BIRCH ST", apn="111-222-333", bp=(d7, 1))],
        {(2021, P): 3}, cells={(2, P): "blanked", (3, P): "blanked"}, p7="on")
    add("R7-7b shared parcel and no other key: no link",
        [mk(1, 2022, addr="200 BIRCH ST", apn="111-222-333", bp=(d7, 3)),
         mk(2, 2021, addr="202 OAK ST", apn="111-222-333", bp=(d7, 1)),
         mk(3, 2021, addr="204 OAK ST", apn="111-222-333", bp=(d7, 1))],
        {(2021, P): 5}, p7="on")
    add("R7-8 precondition: Chino pair, two count-1 rows sharing a project name, no project row (P7 on)",
        [mk(1, 2023, trk="n/a", proj="B22-0591", addr="4841 GETTYSBURG AVE", apn="1016421170000", cat="ADU",
            bp=("2023-09-05", 1)),
         mk(2, 2025, trk="99999", proj="B22-0591", addr="12683 RUSSELL AVE", apn="1016421170000", cat="ADU",
            ent=("2023-09-05", 1), bp=("2023-09-05", 1), co=("2025-01-14", 1))],
        {(2023, P): 2, (2023, E): 1, (2025, C): 1}, p7="on")
    return F


def run_fixture(ref, fx):
    entries = fx["entries"]
    disamb = ref.Disambiguation(entries)
    R = ref.run([dict(r) for r in fx["rows"]], disamb, (), p7_mode=fx["p7"])
    return R


def check_fixture(ref, name, fx):
    """-> list of mismatch strings (empty = the stated units and outcomes hold)."""
    R = run_fixture(ref, fx)
    errs = []
    got = determined_units(ref, R)
    if fx["expect"] is not None and got != fx["expect"]:
        errs.append("units %r != expected %r" % (dict(sorted(got.items())), dict(sorted(fx["expect"].items()))))
    for (src, stage), want in fx["cells"].items():
        c = R.cell_at.get((src, stage))
        have = None if c is None else ref.cell_outcome(c)
        if have != want:
            errs.append("cell (%s,%s) %s != %s" % (src, stage, have, want))
    for (src, stage), frag in fx["notes"].items():
        c = R.cell_at.get((src, stage))
        if c is None or frag not in c.note:
            errs.append("cell (%s,%s) note %r lacks %r" % (src, stage, None if c is None else c.note, frag))
    if fx["typos"] is not None:
        have_t = sorted((t["src"], t["column"]) for t in R.typos)
        if have_t != sorted(fx["typos"]):
            errs.append("typos %r != %r" % (have_t, sorted(fx["typos"])))
    recs = {r["src"]: r["outcome"] for r in ref.outcome_records(R) if r["level"] == "row"}
    for src, want in fx["row_outcomes"].items():
        if recs.get(src) != want:
            errs.append("row %s %s != %s" % (src, recs.get(src), want))
    return errs



# Deliberately broken copies of the reference: (id, patches [(old, new, occurrences)], fixtures that must fail).
# Declared before they were run; a patch that does not apply exactly `occurrences` times is an error.
MUTATIONS = [
    ("identical rows not deduplicated", [('_kill_row(R, s, "identical_row", surv)', "pass", 1)],
     ["T3-1a identical permit rows", "T3-3 R-1 geocoder-only differences"]),
    ("unlabeled exemption removed", [("labeled = _unit_naming(R, first)", "labeled = True", 1)],
     ["T3-1b identical unlabeled rows", "T3-2 Riverside shape 18/2/1"]),
    ("R-2 merge removed", [('_kill_row(R, loser, "d1t" if d1t else "same_filing_one_date", surv)', "pass", 1)],
     ["T3-4a one date differs, no other filing", "T3-7i D1t both in-year (filing 2021)",
      "T3-7ii D1t both off-year (filing 2022): first copy", "T4-4b same-filing conflict, no other filing"]),
    ("R-2 merge and J1 both removed", [('_kill_row(R, loser, "d1t" if d1t else "same_filing_one_date", surv)', "pass", 1),
                                       ('    ("conflict_all_off_year", _rule_conflict_all_off_year),\n', "", 1)],
     ["T3-7ii D1t both off-year (filing 2022): first copy", "T4-4b same-filing conflict, no other filing"]),
    ("J1 latest-filing fallback removed", [("else (latest if _in_window(latest.dyear) else None)", "else None", 1)],
     ["T4-2 J1 earliest out of window"]),
    ("R4 separate entries merged", [("    # R4: separate entries.  Convention:", '    _kill_row(R, j, "mutant", i)\n    # R4:', 1)],
     ["T3-5 R4 two dates differ",
      "T3-6 shared cell, two other dates differ", "T3-9 counts differ, dates equal",
      "T3-10 differing NOTES: one merge entry, one none"]),
    ("other-filing evidence of two ignored", [("two_elsewhere = True", "two_elsewhere = False", 1)],
     ["T3-4b other filing shows two records", "T3-7iv D1t evidence of two (other filing shows two records)"]),
    ("case_file evidence ignored", [('evidence.add("case_file")', "pass", 1)],
     ["T3-4c two_units entry"]),
    ("count flag removed", [('R.flag_row(i, "same_filing_count_differs")', "pass", 1)],
     ["T3-9 counts differ, dates equal"]),
    ("case-file merge removed", [("if verdict in ONE_UNIT_VERDICTS:", "if False:", 1)],
     ["T3-10 differing NOTES: one merge entry, one none"]),
    ("P2 gate removed", [("if fy is None or not _in_window(fy):", "if fy is None:", 1)],
     ["T4-13 M10 filing year 2017"]),
    ("in_year_owner action flipped to blank", [('return ("keep", c.dyear, "in_year_owner", "", flags, None)', 'return ("blank", None, "in_year_owner", "", flags, None)', 1)],
     ["T4-13 M2 one in-year cell", "T4-10 several in-year owners", "T4-7 in-year permit, off-year entitlement relocates"]),
    ("owned_elsewhere removed", [('    ("owned_elsewhere", _rule_owned_elsewhere),\n', "", 1)],
     ["T4-13 M3 in-year plus off-year copy"]),
    ("conflict_with_in_year_owner removed", [('    ("conflict_with_in_year_owner", _rule_conflict_with_in_year_owner),\n', "", 1)],
     ["T4-13 M4 in-year plus off-year other value", "T4-5 in-year owner, off-year other values blanked"]),
    ("J1 options swapped", [("chosen = earliest if _in_window(earliest.dyear) else (latest if _in_window(latest.dyear) else None)",
                             "chosen = latest if _in_window(latest.dyear) else (earliest if _in_window(earliest.dyear) else None)", 1)],
     ["T4-1 J1 earliest in window"]),
    ("J1 rule removed", [('    ("conflict_all_off_year", _rule_conflict_all_off_year),\n', "", 1)],
     ["T4-1 J1 earliest in window"]),
    ("J1 ignores the window", [("chosen = earliest if _in_window(earliest.dyear) else (latest if _in_window(latest.dyear) else None)", "chosen = earliest", 1)],
     ["T4-2 J1 earliest out of window", "T4-3 J1 both out of window"]),
    ("out_of_window removed", [('    ("out_of_window", _rule_out_of_window),\n', "", 1)],
     ["T4-6 2017 entitlement and 2018 permit in filing 2018", "T4-13 M6 2017 entitlement plus 2018 permit"]),
    ("stale_carrier removed", [('    ("stale_carrier", _rule_stale_carrier),\n', "", 1)],
     ["T4-8 stale carrier in three later filings"]),
    ("near_unit_copy removed", [('    ("near_unit_copy", _rule_near_unit_copy),\n', "", 1)],
     ["T4-13 M8 NEAR pair, off-year copy in two filings"]),
    ("only_record action flipped to blank", [('return ("relocate", c.dyear, "only_record", "", [], None)', 'return ("blank", None, "only_record", "", [], None)', 1)],
     ["T4-13 M9 one off-year cell", "T4-9 Chino two addresses one permit id"]),
    ("undated removed", [('    ("undated", _rule_undated),\n', "", 1)],
     ["T4-11a undated with dated twin", "T4-11b undated without twin"]),
    ("Copies merge removed", [('_kill_row(R, s, "copy_field", intact[0])', "pass", 1)],
     ["T3-8a Hemet malformed APN copy", "T3-8b blank-id copy", "T3-8c blank-NOTES copy (J2: notes on one side only deduplicate)"]),
    ("Copies: the named malformed APN (22197) read as intact", [('if col == "APN" and _squash(value) in NAMED_MALFORMED_APNS:', "if False:", 1)],
     ["T3-8a Hemet malformed APN copy"]),
    ("Copies: damaged APN read as intact", [('if col == "APN" and _apn_state(value)[0] == "unknown":', "if False:", 1)],
     ["T3-8e damaged APN copy"]),
    ("Copies: the bad row survives", [('_kill_row(R, s, "copy_field", intact[0])', '_kill_row(R, intact[0], "copy_field", s)', 1)],
     ["T3-8b blank-id copy"]),
    ("Copies: several intact values merged into the first", [("if len({vals[s][k] for s in intact}) > 1:", "if False:", 1)],
     ["T3-8d blank id beside two intact ids: gap"]),
    ("survivor order: in-year step dropped", [("lambda v, y: y == fy", "lambda v, y: False", 1)],
     ["T3-7iii D1t year-digit pair, in-year wins", "T3-4d R-2 both dates agreed by different filings: in-year date survives"]),
    ("survivor order: other-filing agreement step dropped", [("lambda v, y: v in agreed", "lambda v, y: False", 1)],
     ["T4-4a same-filing conflict, other filing decides"]),
    ("survivor order: last copy instead of first", [("return cands[0][0], True", "return cands[-1][0], True", 1)],
     ["T3-7ii D1t both off-year (filing 2022): first copy", "T3-7v D1t both dates agreed by different filings: one unit, first copy"]),
    ("D1t exempt from evidence of two", [("    if two_elsewhere:  # R-2", "    if two_elsewhere and not d1t:  # R-2", 1)],
     ["T3-7iv D1t evidence of two (other filing shows two records)"]),
    ("rule 5 ignores other filings' agreement", [("agreed = {(o.cdate, o.count) for o in grp if o.fyear != fy}", "agreed = set()", 1)],
     ["T4-4c rule 5 same-filing conflict, other filing decides the copy"]),
    ("NEAR copies: latest filing survives", [("surv = min(near + [c], key=lambda o: (o.fyear, o.src))", "surv = max(near + [c], key=lambda o: (o.fyear, o.src))", 1)],
     ["T4-13 M8 NEAR pair, off-year copy in two filings", "T4-13 M8b NEAR pair, earliest filing is the later row"]),
    ("R7 off", [('    if mode == "off":\n        return\n    counted', "    if True:\n        return\n    counted", 1)],
     ["R7-1 project row 10 (2022) over six unit rows (2021), linked by PROJECT_NAME"]),
    ("R7 precondition removed", [("if not any(c.count > 1 for c in cells):  # precondition: a project row exists", "if False:", 1)],
     ["R7-8 precondition: Chino pair, two count-1 rows sharing a project name, no project row (P7 on)"]),
    ("R7 range link removed", [("def _range_linked(a, b, mha=False, mhb=False, dira=None, dirb=None):\n", "def _range_linked(a, b, mha=False, mhb=False, dira=None, dirb=None):\n    return False\n", 1)],
     ["R7-5a address range 661-685 links 663 and 665, not 687", "R7-5b address list 12&14 links 12 and 14, not 16"]),
    ("R7 project-number link removed", [('        for k in _project_keys(R, r):\n            blocks[("T", jc, k)].append(s)\n', "", 1)],
     ["R7-6 shared project number (unit rows show it on two addresses, project row on none)"]),
    ("R7 project-name link removed", [('blocks[("N", jc, name)].append(s)', "pass", 1)],
     ["R7-1 project row 10 (2022) over six unit rows (2021), linked by PROJECT_NAME"]),
    ("R7 parcel needs no corroboration", [("if same_street or same_name or (_project_keys(R, a) & _project_keys(R, b)):", "if True:", 1)],
     ["R7-7b shared parcel and no other key: no link"]),
    ("R7 parcel street corroboration removed", [("same_street = ka is not None and kb is not None and ka[1] == kb[1]", "same_street = False", 1)],
     ["R7-7a shared parcel corroborated by the same street name links"]),
    ("R7 ignores the date", [("ev[(find(c.src), c.stage, c.date)].append(c)", "ev[(find(c.src), c.stage)].append(c)", 1)],
     ["R7-4 same stage, different date: all counted"]),
    ("R7 compares forms inside one filing", [("by_fil[c.fyear].append(c)", "by_fil[(c.fyear, c.count > 1)].append(c)", 1)],
     ["R7-3 project row and unit rows in one filing: all counted (across filings only)"]),
    ("R7 ties go to the project filing", [("win = next((f for f in tied if any(c.dyear == c.fyear for c in by_fil[f])), min(tied))", "win = max(tied)", 1)],
     ["R7-2a ten unit rows against project row 10: tie goes to the in-year filing"]),
    ("R7 keeps the smaller total", [("best = max(totals.values())", "best = min(totals.values())", 1)],
     ["R7-2b twelve unit rows against project row 10: larger total kept, flagged",
      "R7-1 project row 10 (2022) over six unit rows (2021), linked by PROJECT_NAME"]),
]


def failing_fixtures(ref_mod):
    out = set()
    for name, fx in fixtures(ref_mod).items():
        try:
            errs = check_fixture(ref_mod, name, fx)
        except Exception as exc:  # a broken copy may crash; that fixture fails too
            errs = ["crash %r" % exc]
        if errs:
            out.add(name)
    return out


def apply_mutation(text, patches):
    for old, new, n in patches:
        if text.count(old) != n:
            raise AssertionError("patch applies %d times, expected %d: %r" % (text.count(old), n, old))
        text = text.replace(old, new)
    return text


class T0f1_StdlibOnly(unittest.TestCase):
    def test_imports_are_standard_library(self):
        bad = [m for m in imported_modules(REF_PATH) if m.startswith(".") or m not in STDLIB]
        self.assertEqual(bad, [], "non-stdlib imports: %r" % bad)

    def test_failing_state_an_apr_identity_import_is_caught(self):
        import tempfile
        text = open(REF_PATH, encoding="utf-8").read() + "\nimport apr_identity\n"
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "broken_reference.py")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(text)
            bad = [m for m in imported_modules(p) if m.startswith(".") or m not in STDLIB]
        self.assertEqual(bad, ["apr_identity"])


class T0f2_Fixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ref = load_reference()
        cls.fx = fixtures(cls.ref)

    def test_every_fixture_holds(self):
        failed = {n: e for n, fx in self.fx.items() for e in [check_fixture(self.ref, n, fx)] if e}
        self.assertEqual(failed, {}, "\n" + "\n".join("%s: %s" % kv for kv in failed.items()))

    def test_gap_registry_holds_only_the_open_gap(self):
        self.assertEqual(sorted(self.ref.GAPS), ["G_COPY_MULTIPLE_INTACT"])


class T0f2_BrokenCopies(unittest.TestCase):
    """Failing state of T0f-2: each fixture that holds on the reference fails on a broken copy."""

    @classmethod
    def setUpClass(cls):
        cls.ref = load_reference()
        cls.text = open(REF_PATH, encoding="utf-8").read()
        cls.base_fail = failing_fixtures(cls.ref)
        cls.fail_by_mut = {}
        for i, (name, patches, must) in enumerate(MUTATIONS):
            mod = load_reference_text(apply_mutation(cls.text, patches), "reference_mutant_%d" % i)
            cls.fail_by_mut[name] = failing_fixtures(mod)

    def test_each_mutation_breaks_its_declared_fixtures(self):
        for name, patches, must in MUTATIONS:
            missing = [f for f in must if f not in self.fail_by_mut[name]]
            self.assertEqual(missing, [], "mutation %r did not break %r" % (name, missing))

    def test_every_holding_fixture_fails_on_some_broken_copy(self):
        holding = set(fixtures(self.ref)) - self.base_fail
        broken = set().union(*self.fail_by_mut.values())
        self.assertEqual(sorted(holding - broken), [])




# --------------------------------------------------------------------------------------------
# C6 reference fixes (2026-11-29): the checks live in tests/reference/c6_checks.py; each patch below is a deliberately
# broken copy of the reference that must turn the named checks (prefix match on the check name) red.
# --------------------------------------------------------------------------------------------

C6_CHECKS_PATH = os.path.join(HERE, "reference", "c6_checks.py")


def c6_results(ref_mod):
    spec = importlib.util.spec_from_file_location("c6_checks_under_test", C6_CHECKS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = {}
    for name, fn in mod.build(ref_mod):
        try:
            out[name] = fn()
        except Exception as exc:  # a broken copy may crash; that check is red
            out[name] = (False, "crash %r" % exc)
    return out


C6_MUTATIONS = [
    ("J3 prefix forms removed", [("    bare_variants = [_unprefixed(v) for v in variants]\n", "    bare_variants = []\n", 1)], ["C   J3"]),
    ("C6-2 project ids enter a tracking-vs-tracking comparison",
     [('    if ta and tb:\n        return "equal" if meet(ta, tb) else "differs"\n', "", 1)], ["C6-2 disjoint"]),
    ("C6-2 project ids can make permits differ",
     [('return "equal" if meet(ta + pa, tb + pb) else "missing"', 'return "equal" if meet(ta + pa, tb + pb) else "differs"', 1)],
     ["C6-2 a PROJECT_NAME"]),
    ("I: one_unit entry never merges two dates", [("elif live and ci.count == cj.count:", "elif False:", 1)], ["I   one_unit entry, permit", "I   one_unit entry, completion"]),
    ("J: `#` glued to a designator word kept",
     [('toks = [x for t in toks for x in (("#", t[1:]) if t.startswith("#") and t[1:] in _DESIG else (t,))]', "toks = toks", 1)], ["J   address"]),
    ("J: first designator word names the designator", [('units.append((_DESIG[named[-1]] if named else "#", ident', "units.append((_DESIG[t], ident", 1)], ["J   address"]),
    ("N: all-zero APN not missing", [('    if not digits.strip("0"):\n        return "missing", ""\n', "", 1)], ["N   all-zero"]),
    ("Copies: mirrored APN/PRIOR_APN field dropped",
     [('fields.append((cols.index("APN"), (cols.index("APN"), cols.index("PRIOR_APN"))))', "pass", 1)], ["N   Hemet"]),
    ("C6-3 project number counts as a permit for R3", [("return bool(trk or prj) or", "return bool(_view(row)[0]) or", 1)], ["C6-3 identical rows whose only id"]),
    ("C6-4 R7 links across stages and dates",
     [('events[(r["JURIS_NAME"], r["CNTY_NAME"], c.stage, c.date)].append(c)', 'events[(r["JURIS_NAME"], r["CNTY_NAME"])].append(c)', 1)], ["C6-4 R7"]),
    ("C6-20: R7 merges project rows", [("        if sum(1 for c in cells if c.count > 1) > 1 and not any(i in srcs and j in srcs for i, j in R.reconcile):", "        if False:", 1)], ["C6-20 R7", "U2  C6-20"]),
    ("9: fractions not part of the house number", [('_HNUM = r"\\d+(?:[A-Z](?![A-Z]))?(?:\\s+\\d+/\\d+)?"', '_HNUM = r"\\d+(?:[A-Z](?![A-Z]))?"', 1)], ["9   fraction"]),
    ("11: hyphen letter is not a designator", [('hyphen_unit = [("UNIT", hy.group(2))]', "hyphen_unit = []", 1)], ["11  `15977-A"]),
    ("3: a letter glued to the house number is its suffix", [("(?:[A-Z](?![A-Z]))?", "[A-Z]?", 1)], ["11  `15977-A"]),
    ("1: intersections missing", [("if _CONNECTOR.search(stripped) and len(suffix_words) >= 2:", "if False:", 1)], ["F1  intersections"]),
    ("7: street without house number missing",
     [('if suffix_words or (first and first[0] in ("HWY", "HIGHWAY")):', "if False:", 1)], ["F2  a street name", "F6  convention 12"]),
    ("10: any trailing number is a designator", [('|\\d{1,3}[A-Z]?(?:&', '|\\d+[A-Z]?(?:&', 1)], ["F7  convention 10"]),
    ("1: street text with no digit read as an address",
     [('    if not any(re.search(r"\\d", part) and not _LOCALITY_TAIL.match(part.strip()) for part in s.split(",")):\n        return None\n', "", 1)], ["F2  a street name"]),
    ("7: `5TH ST` read as house number 5", [("if _ORDINAL_LED.match(s) or not _LEADING_DIGIT.match(s):", "if not _LEADING_DIGIT.match(s):", 1)], ["F2  a street name"]),
    ("6: exponent APN not unknown", [('if d in ("sci", "date"):', 'if d == "date":', 1)], ["F3  APN item 6"]),
    ("6: designator words in APN not damage", [("if _APN_DESIGNATOR.search(s) or (len(tokens) > 1", "if False or (len(tokens) > 1", 1)], ["F3  APN item 6"]),
    ("3: project numbers scoped to their filing",
     [('by_juris[r.get("JURIS_NAME", "")] for r in rows', '{k for (j, y, k), a in seen.items() if j == r.get("JURIS_NAME", "") and y == str(r.get("YEAR", "")) and len(a) >= 2} for r in rows', 1)],
     ["F4  item 3"]),
    ("`APT #5` keeps the #", [('ident = toks[j][1:] if toks[j].startswith("#") and len(toks[j]) > 1 else toks[j]', "ident = toks[j]", 1)], ["F5  `APT #5`"]),
    ("R1: triangle ownership removed", [("same_edges = [e for e in same_edges if e not in dropped]", "same_edges = same_edges", 1)], ["S20 C6-15"]),
    ("R2: separator-removed and zero-stripped forms compared with each other",
     [('forms.add(("sep", re.sub(r"[^A-Z0-9]", "", v)))', 'forms.add(("norm", re.sub(r"[^A-Z0-9]", "", v)))', 1)], ["R2  item 2"]),
    ("R3: placeholder phrases kept as addresses", [("if not s or _PLACEHOLDER_PHRASES.search(s):", "if not s:", 1)], ["R3  convention 5"]),
    ("R5: `BLDG#` glued sign kept in the word", [('((t[:-1], "#") if t.endswith("#") and t[:-1] in _DESIG else (t,))', "(t,)", 1)], ["R5  item 5"]),
    ("R6: a street address without house number names a unit",
     [('(p is not None and p["nums"][0] != "@")', "(p is not None)", 1)], ["R6  P5/C6-3"]),
    ("R7: rule-5-blanked partners stay in the near group", [("and not _blanked_by_rule5(R, o, cache)]", "]", 1)], ["R7  P6 rules 7/8"]),
    ("R7: stale carrier ignores NEAR copies", [("surv = min(same + _near_copies(R, c, x, cache), key=", "surv = min(same, key=", 1)], ["R7  P6 rules 7/8"]),
    ("R8: only blank counts as a missing copy field", [("if item1_missing(col, value):", 'if not (value or "").strip():', 1)], ["R8  C6-1"]),
    ("R9: project row related to a count-1 row by P6",
     [("related = lambda o: o is c or not (((c.count > 1) != (o.count > 1) and 1 in (c.count, o.count))", "related = lambda o: o is c or not ((False and 1 in (c.count, o.count))", 1)], ["R9  C6-6"]),
    ("R10: a missing PROJECT_NAME links", [('if name and not item1_missing("PROJECT_NAME", name):  # C6-7', "if name:", 1)], ["R10 C6-7"]),
    ("R10: a digit-free PROJECT_NAME counts as missing",
     [('    if col in ("APN", "PRIOR_APN"):\n        return _apn_state(v)[0] == "missing"\n', '    if col in ("APN", "PRIOR_APN"):\n        return _apn_state(v)[0] == "missing"\n    if col == "PROJECT_NAME":\n        return not re.search(r"\\d", v)\n', 1)], ["R10 C6-7"]),
    ("R11: the census ignores PROJECT_NAME ids",
     [('        for t in trk + prj:\n            per_filing[', '        for t in trk:\n            per_filing[', 1)], ["R11 C6-8"]),
    ("R12: D1t merges rows that name no unit", [("if _unit_naming(R, A) and _unit_naming(R, B):", "if True:", 1)], ["R12 C6-9"]),
    ("R13: PRIOR_APN is not a parcel value", [("if any(_apn_equal(x, y) for x in va for y in vb):", "if False:", 1)], ["R13 C6-10"]),
    ("R14: different directionals compare equal", [('if pa["dir"] and pb["dir"] and pa["dir"] != pb["dir"]:', "if False:", 1)], ["R14 convention 13"]),
    ("R14: one-sided directional reads eq", [('(pa["suffix"] == pb["suffix"] and pa["dir"] == pb["dir"] and not missing_suffix)', '(pa["suffix"] == pb["suffix"] and not missing_suffix)', 1)], ["R14 convention 13"]),
    ("R14: R7 street name ignores the directional", [(" and _dir_compatible(_street_dir(a, R.ctx), _street_dir(b, R.ctx))", "", 1)], ["R14 R7"]),
    ("R14: R7 links different directionals", [("return not (da and db and da != db)", "return True", 1)], ["R14 R7"]),
    ("R14: R7 one-sided directional is a different street", [("return not (da and db and da != db)", "return da == db", 1)], ["R14 R7"]),
    ("R15: spacing around & kept", [('s = re.sub(r"\\s*&\\s*", "&", s)', "s = s", 1)], ["R15 convention 14"]),
    ("R15: apostrophes kept", [('"", s)  # convention 14: apostrophes inside a name drop', '"\'", s)  # convention 14', 1)], ["R15 convention 14"]),
    ("R16: parenthesized text always dropped",
     [('lambda m: " " + m.group(1) + " " if _PAREN_DESIGNATOR.search(m.group(1)) else " ", s)', 'lambda m: " ", s)', 1)], ["R16 convention 15"]),
    ("S1: (a) planning against building removed", [('if not overlap and {tuple(ca), tuple(cb)} == {("PLANNING",), ("BUILDING",)}:', "if False:", 1)], ["S1  C6-11"]),
    ("S1: shared stage event not required", [(" or not _shared_count_one_event(a, b)\n", "\n", 1)], ["S1  C6-11"]),
    ("S1: UNIT_CAT not required to be equal",
     [('!= _squash(b.get("UNIT_CAT", "")).upper() or not _shared_count_one_event(a, b)\n', '!= _squash(b.get("UNIT_CAT", "")).upper() and False or not _shared_count_one_event(a, b)\n', 1)],
     ["S1  C6-11"]),
    ("S2: (b) same permit twice removed", [('return "b" if both and _same_permit_twice(a, b, ctx, comps) else None', "return None", 1)], ["S2  C6-11"]),
    ("S2: scopes ignored", [("    if _scope_differs(a, b):\n        return False\n", "", 1)], ["S2  C6-11"]),
    ("S2: attached housing on different parcels merged", [('    return not (_squash(a.get("UNIT_CAT", "")).upper() in _ATTACHED and comps["parcel"] == "differs")', "    return True", 1)], ["S2  C6-11"]),
    ("S2: differing NOTES merge", [("    if na and nb and na != nb:  # J2: records whose NOTES differ merge only by a per-case verdict\n        return False\n", "", 1)], ["S2  C6-11"]),
    ("S2: an id that is the street address is a permit",
     [('if house and re.match(r"^\\s*0*%s\\b\\s*[A-Z]" % re.escape(house.lstrip("0")), txt):', "if False:", 1)], ["S2  C6-11"]),
    ("S2: a parcel-shaped id is a permit", [('if re.fullmatch(r"\\d{3,4}-\\d{3,4}-\\d{3,4}(?:-\\d{3,4})?", txt):', "if False:", 1)], ["S2  C6-11"]),
    ("S3: NOTES designator unused", [("if not ua and na and (ub or nb):", "if False:", 1)], ["S3  C6-12"]),
    ("S4: inner codes never labels", [("if len(codes) >= 2 for c in codes}", "if False for c in codes}", 1)], ["S4  C6-13"]),
    ("S4: inner codes always dropped", [('if t["code"] and (juris, t["code"][0]) in ctx.drop_codes:', 'if t["code"]:', 1)], ["S4  C6-13"]),
    ("S5: any word with a digit is a PROJECT_NAME id", [('if re.search(r"[A-Z]", w) and len(re.findall(r"\\d", w)) >= 3:', 'if re.search(r"\\d", w):', 1)], ["S5  C6-14"]),
    ("S6: triangle owner is the last partner", [("owner = _triangle_owner(R, ctx, k, cands, same_set)", "owner = max(cands)", 1)], ["S6  C6-15"]),
    ("S6: stage event criterion dropped", [("lambda u: _shared_events(R, rk, R.rows[u]) == max(_shared_events(R, rk, R.rows[v]) for v in cands) > 0,", "lambda u: False,", 1)], ["S6  C6-15"]),
    ("S6: designator criterion dropped", [("lambda u: bool(_record_designators(rk)) and", "lambda u: False and", 1)], ["S6  C6-15"]),
    ("S6: parcel criterion dropped", [('R.rows[u].get("PRIOR_APN", "")) == "equal",', 'R.rows[u].get("PRIOR_APN", "")) == "equal" and False,', 1)], ["S6  C6-15"]),
    ("S7: intersection APNs are no evidence", [('if pa_ is not None and pa_["nums"][0] == "@" and pa_["core"][0] == "X":', "if False:", 1)], ["S7  C6-16"]),
    ("E5: stray word after the suffix ignored by the missing-suffix rule", [('pb["suffix"] and not pa.get("stray") or _join_core(wb) == _join_core(wa[:-1]) and pa["suffix"] and not pb.get("stray")', 'pb["suffix"] or _join_core(wb) == _join_core(wa[:-1]) and pa["suffix"]', 1)], ["E5  convention 16"]),
    ("E6: a letter range after the suffix is no designator", [('len(tail) == 3 and tail[1] in ("-", "") and', 'len(tail) == 9 and tail[1] in ("-", "") and', 1)], ["E6  convention 21"]),
    ("E7: the completion exemption of the stage-conflict limit removed", [("and not _shared_completion(a, b)", "and True", 1)], ["E7  C6-11"]),
    ("E8: a per-case entry applies to every stage", [("if rel.entries.get(stage) not in ONE_UNIT_VERDICTS:", "if False:", 1)], ["E8  C6-23"]),
    ("E9: a J1 group joins only direct SAME neighbours", [("x.cluster_cells = [o for o in _live_dated(R, members, c.stage) if related(o)]", "x.cluster_cells = [o for o in _live_dated(R, members, c.stage) if related(o) and (o is c or o.src in R.same_nb.get(c.src, ()))]", 1)], ["E9  C6-23"]),
    ("E10: the flag counts links ownership dropped", [("if any(o.fyear != c.fyear and not _same_val(o, c) for o in x.inyear):", "if any(o.fyear != c.fyear and not _same_val(o, c) for o in x.inyear + [R.cell_at[(s, c.stage)] for s in R.same_nb.get(c.src, ()) if (s, c.stage) in R.cell_at and R.cell_at[(s, c.stage)].dyear == R.cell_at[(s, c.stage)].fyear]):", 1)], ["E10 C6-23"]),
    ("E11: WY is not a suffix word", [('("WAY", "WAY"), ("WY", "WAY"),', '("WAY", "WAY"),', 1)], ["E11 convention 16"]),
    ("E12: a hyphen after the house number stays in the street", [('    line = re.sub(r"^(\\d+)\\s*-\\s*(?=[A-Z])", r"\\1 ", line)\n', "", 1)], ["E12 convention 24"]),
    ("E13: a letter before a locality tail is no designator", [(' or (re.fullmatch(r"[A-Z]", tail[0]) and tail[0] not in _DIRECTIONS)):', '):', 1)], ["E13 convention 18"]),
    ("E14: a number after HIGHWAY is a space number", [(' and body[-2] not in ("HIGHWAY", "HWY", "ROUTE", "RTE", "SR"):', ':', 1)], ["E14 convention 22"]),
    ("E15a: list numbers compare in order", [('if sorted(pa["nums"]) != sorted(pb["nums"]):', 'if pa["nums"] != pb["nums"]:', 1)], ["E15 item 5"]),
    ("E15b: the address key keeps the list order", [('(tuple(sorted(p["nums"])), _join_core(p["core"]))\n\n\ndef _address_key', '(p["nums"], p["core"])\n\n\ndef _address_key', 1)], ["E15 item 5"]),
    ("E16: the candidate block uses only the first street word", [('            if isinstance(core, str):\n                blocks[("A", jc, ak[0][0], core)].append(r["src"])', "", 1)], ["E16 convention 25(d)"]),
    ("E17: a period on the suffix makes a lone letter a unit", [('for w in (x.replace(".", "") for x in spaced[1:])):', 'for w in spaced[1:]):', 1)], ["E17 convention 14"]),
    ("G1b: the locality tail strips only when the other address has no suffix word", [('if (long_.get("ltail") and not long_["suffix"] and all(', 'if (long_.get("ltail") and not long_["suffix"] and not short["suffix"] and all(', 1)], ["G1  convention 25(a)", "E18 convention 25(a)"]),
    ("S7b: any address whose core is X reads as an intersection", [('pa_["nums"][0] == "@" and pa_["core"][0] == "X"', 'pa_["core"][0] == "X"', 1)], ["S7b  C6-16"]),
    ("S8: only the first flag kept", [("c.flags.extend(f for f in flags if f not in c.flags)", "c.flags.extend(f for f in flags if f not in c.flags and not c.flags)", 1)], ["S8  C6-17"]),
    ("S9: the in-year owner's conflicting count is not blanked", [("diff = [o for o in x.owners if not _same_val(o, c)]", "diff = []", 1)], ["S9  C6-18"]),
    ("S10: the first suffix word is the suffix",
     [("idx = next((k for k in range(len(body) - 1, 0, -1) if body[k] in _SUFFIXES), None)", "idx = next((k for k in range(1, len(body)) if body[k] in _SUFFIXES), None)", 1)], ["S10 convention 16"]),
    ("S10: suffix difference never pre", [('if comps["address"] == "ne" and _suffix_only_difference(a, b) and', 'if False and', 1)], ["S10 convention 16"]),
    ("S10: doubled suffix kept", [("if not (squeezed and w in _SUFFIXES and squeezed[-1] in _SUFFIXES and _SUFFIXES[w] == _SUFFIXES[squeezed[-1]]):", "if True:", 1)], ["S10 convention 16"]),
    ("S11: all-zero house number is a number", [('if re.fullmatch(r"0+", nums[0]):', "if False:", 1)], ["S11 convention 17"]),
    ("S12: a unit before a locality tail is no designator", [("if tail and re.fullmatch(", "if len(tail) == 1 and re.fullmatch(", 1)], ["S12 convention 18"]),
    ("S13: no split between id-like words", [("if cur and _id_like(cur[-1]) and _id_like(w):", "if False:", 1)], ["S13 convention 19"]),
    ("S13: a newline does not split", [('_SPLIT_RE = re.compile(r"[;/&:|\\n]|', '_SPLIT_RE = re.compile(r"[;/&:|]|', 1)], ["S13 convention 19"]),
    ("S13: split at every whitespace", [("if cur and _id_like(cur[-1]) and _id_like(w):", "if cur:", 1)], ["S13 convention 19"]),
    ("S14: the census never joins equal tokens", [("if find(nx) != find(ny) and tok_equal(items[nx][0], items[ny][0], ctx0, j, j):", "if False:", 1)], ["S14 re-run 2"]),
    ("S15: separate entries still related", [("or (min(c.src, o.src), max(c.src, o.src), c.stage) in R.separate)", "or False)", 1)], ["S15 re-run 2"]),
    ("S16: `...000` suffix not tolerated in R7", [("for key_ in {dg, dg[:-3] if dg.endswith(\"000\") and len(dg) > 3 else dg}:", "for key_ in {dg}:", 1)], ["S16 re-run 2"]),
    ("S16: PRIOR_APN not a parcel value in R7", [('for col in ("APN", "PRIOR_APN"):  # C6-10', 'for col in ("APN",):  # C6-10', 1)], ["S16 re-run 2"]),
    ("S17: address list parsed as one text", [('    if ";" in s:\n        return _parse_address_list(s, mh)\n', "", 1)], ["S17 re-run 2", "V2  convention 21"]),
    ("S19: later copies in the earliest filing not blanked",
     [('    return ("blank", None, "stale_carrier", "", [], surv.src)  # the rest are blanked, also later copies in the earliest filing\n',
       '    if c.fyear != surv.fyear:\n        return ("blank", None, "stale_carrier", "", [], surv.src)\n    return None\n', 1)], ["S19 P6 rule 7"]),
    ("S20: ownership processed in file order",
     [('for k in sorted(nb, key=lambda s: (int(R.rows[s]["YEAR"]), tuple(R.rows[s].get(c, "") for c in R.cols), s)):  # not by file position', "for k in sorted(nb):", 1)],
     ["S20 C6-15"]),
    ("S21: SAME link no better than a NEAR link", [("lambda u: (min(k, u), max(k, u)) in same_set,  # a SAME link over a NEAR link", "lambda u: False,", 1)], ["S21 C6-15"]),
    ("S22: SAME pairs not deduplicated", [('        if rel.verdict != "SAME" or rel.entries or A["YEAR"] != B["YEAR"] or not _house_rule(A, B, R.ctx, rel.components, True):', "        if True:", 1)], ["S22 C6-11"]),
    ("S22: overlapping id sets count as equal",
     [("return bool(ia and ib) and all(any(tok_equal(x, y, ctx, ja, jb) for y in ib) for x in ia) and all(any(tok_equal(x, y, ctx, ja, jb) for x in ia) for y in ib)", "return bool(ia and ib) and any(tok_equal(x, y, ctx, ja, jb) for x in ia for y in ib)", 1)], ["S22 C6-11"]),
    ("S23: a PROJECT_NAME id is no usable permit", [("return bool(trk or prj) or", "return bool(trk) or", 1)], ["S23 C6-14"]),
    ("S24: the first copy always survives", [("surv = next((s for s in g if _coord_recurs(R, s)), g[0])", "surv = g[0]", 1)], ["S24 identical rows"]),
    ("S24: an address list is not its first element", [('    first["all_nums"] = tuple(nums)\n', '    first["all_nums"] = tuple(nums)\n    first["nums"] = tuple(nums)\n', 1)], ["S24 identical rows"]),
    ("T1: any word with 1 digit is a PROJECT_NAME id", [('and len(re.findall(r"\\d", w)) >= 3:', 'and len(re.findall(r"\\d", w)) >= 1:', 1)], ["T1  C6-14"]),
    ("T3: any parenthesized unit text is a designator", [("_PAREN_DESIGNATOR.search(m.group(1))", "_UNIT_WORD.search(m.group(1))", 1)], ["T3  convention 15"]),
    ("T3: a street named by a direction loses its name", [("if sfx0 is not None and sfx0 >= 1 and not numbered and all(w in _DIRECTIONS for w in body[:sfx0]):", "if False:", 1)], ["T3  convention 15"]),
    ("T5: only identical permit ids merge the shared event",
     [('or not _house_rule(A, B, R.ctx, rel.components, True):', 'or not _same_permit_twice(A, B, R.ctx, rel.components):', 1)], ["T5  C6-11"]),
    ("U1: a `unit_ne` link joins cells", [('            elif rel.components["address"] != "unit_ne":  # C6-19: a `unit_ne` link (different designators) joins no cells', "            elif True:", 1)], ["U1  C6-19"]),
    ("U1: `unit_ne` partners are not two projects", [(' or rel_.components["address"] == "unit_ne"', "", 1)], ["U1  C6-19"]),
    ("U3: a NEAR link joins a J1 group", [("    return [o for o in x.cluster_cells\n            if o.dyear != o.fyear", "    return [o for o in x.cluster_cells + x.near_cells\n            if o.dyear != o.fyear", 1)], ["U3  P6 rules 5 and 8"]),
    ("U4: `AND` between house numbers is no number list", [('(?:\\s*(?:[-&/]|AND)\\s*%s)*)', '(?:\\s*(?:[-&/])\\s*%s)*)', 1)], ["U4  `AND`"]),
    ("U5: the lone letter is never a unit", [('if p is None or ctx is None or not p["trail"] or (row.get("JURIS_NAME", ""), p["nums"], p["core"]) not in ctx.letter_streets:', "if True:", 1)], ["U5  convention 20", "U1  C6-19"]),
    ("U5: the lone letter is always a unit", [('or not p["trail"] or (row.get("JURIS_NAME", ""), p["nums"], p["core"]) not in ctx.letter_streets:', 'or not p["trail"]:', 1)], ["U5  convention 20"]),
    ("V1: concatenated NOTES not flagged", [('                if verdict == "one_unit_concat_notes":\n                    R.flag_row(s, "one_unit_concat_notes")  # row level only (C6-17)\n', '                if False:\n                    R.flag_row(s, "one_unit_concat_notes")  # row level only (C6-17)\n', 1)], ["V1  C6-17"]),
    ("V3: a blank PROJECT_NAME is a different scope", [("or bool(sa and sb and sa != sb)", "or bool(sa != sb)", 1)], ["V3  C6-11"]),
    ("V4: rule 7 needs two filings", [("or len(same) < 2:  # P6 rule 7", "or len({o.fyear for o in same}) < 2:  # P6 rule 7", 1)], ["V4  P6 rule 7", "Y1  C6-21"]),
    ("V4: rows counted one per row collapsed", [('{"unlabeled_identical_row", "same_filing_count_differs"}', "set()", 1)], ["V4  P6 rule 7", "S15 re-run 2"]),
    ("V5: `S AVENUE 20` read as street S", [("not numbered and all(w in _DIRECTIONS for w in body[:sfx0])", "all(w in _DIRECTIONS for w in body[:sfx0])", 1)], ["V5  numbered avenues", "W3  R7"]),
    ("W1: MH space number needs a suffix word", [('if mh and len(body) >= 2 and re.fullmatch(r"\\d{1,3}", body[-1]) and body[-2] not in ("HIGHWAY", "HWY", "ROUTE", "RTE", "SR"):', "if False:", 1)], ["W1  convention 22"]),
    ("W2: an address held in PROJECT_NAME is not read", [('if p is not None and p["nums"][0] != "@" and p["suffix"]:', "if False:", 1)], ["W2  convention 23"]),
    ("W2: PROJECT_NAME text without a suffix is an address", [('if p is not None and p["nums"][0] != "@" and p["suffix"]:', 'if p is not None and p["nums"][0] != "@":', 1)], ["W2  convention 23"]),
    ("X1: a reconcile entry does not override C6-20", [("and not any(i in srcs and j in srcs for i, j in R.reconcile):", "and False:", 1)], ["X1  Revision 113"]),
    ("X2: R7 reads the trailing letter as a directional", [("p = _effective_parse(row, ctx)\n    return () if p is None else p[\"dir\"]", "p = row_parsed(row)\n    return () if p is None else p[\"dir\"]", 1)], ["X2  Revision 113"]),
    ("X3: a bare fraction after a dash does not borrow the whole number", [('            x = re.match(r"\\d+", nums[-1]).group(0) + " " + x', '            x = x', 1)], ["X3  a bare fraction"]),
    ("Y1: two empty id sets are the same permit",
     [("    if not ia or not ib:\n        return None\n", "", 1), ("return bool(ia and ib) and all(any(tok_equal(x, y, ctx, ja, jb) for y in ib) for x in ia) and all(any(tok_equal(x, y, ctx, ja, jb) for x in ia) for y in ib)", "return all(any(tok_equal(x, y, ctx, ja, jb) for y in ib) for x in ia) and all(any(tok_equal(x, y, ctx, ja, jb) for x in ia) for y in ib)", 1)],
     ["Y1  C6-21"]),
    ("S18: evidence of two reads the cluster only", [("for s in sorted(set(R.members.get(R.cluster.get(src), ())) | R.same_nb.get(src, set())):", "for s in sorted(set(R.members.get(R.cluster.get(src), ()))):", 1)], ["S18 re-run 2"]),
    ("Z1: no guard against joining two projects", [("elif not (comp[ri] & forbidden[rj]):", "else:", 1)], ["Z1  C6-22"]),
    ("Z1: links taken in file order", [("for i, j in sorted(same_edges, key=link_rank):", "for i, j in sorted(same_edges):", 1)], ["S18 re-run 2"]),
    ("A1: entirely different prefixes are the same series", [("    if not p or not q or p == q or p in q or q in p:\n        return True\n", "    return True\n", 1)], ["A1  J3 narrowed"]),
    ("B1: a two_units pair is not flagged", [('elif verdict == "two_units" and "two_units" not in c.flags:', "elif False:", 1)], ["B1  C6-17"]),
    ("B2: `#` kept in a comma-segment designator", [('ident = toks[j][1:] if toks[j].startswith("#") and len(toks[j]) > 1 else toks[j]', "ident = toks[j]", 1)], ["B2  item 5"]),
    ("B3: a leading dash is part of the address", [('    s = re.sub(r"^[^A-Za-z0-9]+(?=\\d)", "", s)', "    s = s", 1)], ["B3  fix task 3", "C5  fix task 3"]),
    ("B4: trailing letters-only words kept", [('    bare_variants += [_TRAILING_WORD.sub("", v) for v in variants + bare_variants]', "    bare_variants += []", 1)], ["B4  item 2"]),
    ("B5: a one-sided directional blocks `pre`", [("and _dir_compatible(pa[\"dir\"], pb[\"dir\"]) and pa[\"suffix\"]", "and pa[\"dir\"] == pb[\"dir\"] and pa[\"suffix\"]", 1)], ["B5  convention 16"]),
    ("B6: `0000` suffix not tolerated", [('for z in ("000", "0000"))', 'for z in ("000",))', 1)], ["B6  item 4"]),
    ("B7: letters-only words between numbers drop", [('    while words and _letters_only(words[-1]):\n        words = words[:-1]\n    kept = " ".join(words)', '    kept = " ".join(w for w in token.split() if not _letters_only(w))', 1)], ["B7  C6-13"]),
    ("B8: a `#n` in a comma segment is not a designator", [('        if t.startswith("#") and len(t) > 1 and t.lstrip("#"):', '        if False:', 1)], ["B8  C6-15"]),
    ("C1: a `#` designator is a kind of its own", [('(x[0] == y[0] or "#" in (x[0], y[0]))', "x[0] == y[0]", 1)], ["C1  item 5"]),
    ("C4: `BLDG#` not split in a segment", [('    toks = [x for t in toks for x in ((t[:-1], "#") if t.endswith("#") and t[:-1] in _DESIG else (t,))]\n    toks = [x for t in toks for x in (("#"', '    toks = toks\n    toks = [x for t in toks for x in (("#"', 1)], ["C4  item 5"]),
    ("C6: a street named by a direction without suffix", [("    elif sfx0 is None and body and all(w in _DIRECTIONS for w in body):", "    elif False:", 1)], ["C6  a street named"]),
    ("D1: a missing trailing suffix word is a different street", [("        if not (wa and wb and (_join_core(wa) == _join_core(wb[:-1]) and pb[\"suffix\"] and not pa.get(\"stray\") or _join_core(wb) == _join_core(wa[:-1]) and pa[\"suffix\"] and not pb.get(\"stray\"))):\n            return \"ne\"", "        return \"ne\"", 1)], ["D1  convention 16"]),
    ("E1: the cell merge runs before P6", [("    _p6_cells(R)\n    _p6_duplicate_entries(R)\n", "    _p6_duplicate_entries(R)\n    _p6_cells(R)\n", 1)], ["E1  C6-11"]),
    ("E2: a doubled hash is not stripped", [('units.append(("#", t.lstrip("#").lstrip("0") or "0"))', 'units.append(("#", t[1:].lstrip("0") or "0"))', 1)], ["E2  item 5"]),
    ("E3: stage conflict ignored by C6-11", [("\n                or (_stage_conflict(a, b) and not _shared_completion(a, b)))", ")", 1)], ["E3  C6-11", "E4  C6-11"]),
    ("G1: the locality tail is never trimmed", [('and len(long_["core"]) > len(short["core"]) and long_["core"][:len(short["core"])] == short["core"]):', "and False):", 1)], ["G1  convention 25(a)"]),
    ("G2: a glued letter stays in the house number", [('if glued and glued.group(2) not in _DIRECTIONS:', "if False:", 1)], ["G2  convention 25(b)", "11  `15977-A"]),
    ("G2: a spaced letter is a street word", [("    elif spaced and re.fullmatch(r\"[A-Z]\", spaced[0]) and spaced[0] not in _DIRECTIONS and any(", "    elif False and any(", 1)], ["G2  convention 25(b)"]),
    ("G3: stray brackets stay", [('    s = re.sub(r"[\\[\\]()]", "", s)  # (c)', '    s = s  # (c)', 1)], ["G3  convention 25(c)"]),
    ("G4: street names compare with their spaces", [('if _join_core(pa["core"]) != _join_core(pb["core"]):', 'if pa["core"] != pb["core"]:', 1)], ["G4  convention 25(d)"]),
    ("G5: punctuation inside a designator stays", [('clean = lambda ident: re.sub(r"[^A-Z0-9]", "", ident) or ident', 'clean = lambda ident: ident', 1)], ["G5  convention 25(e)"]),
    ("G6: a comma after a directional stays", [('    s = re.sub(r"^(\\d+[A-Z]?)\\s+(%s)\\s*,\\s*(?=[A-Z]{2})" % _alt(_DIRECTIONS), r"\\1 \\2 ", s)  # (f)', '    s = s  # (f)', 1)], ["G6  convention 25(f)"]),
    ("G7: a glued half stays glued", [("    half = _GLUED_HALF.match(raw)\n", "    half = None\n", 1)], ["G7  convention 25(g)"]),
    ("G8: `& A` stays in the name", [('lambda m: m.group(1) + " # " + m.group(2) if m.group(1) in _SUFFIXES else m.group(0), s)  # (h)', 'lambda m: m.group(0), s)  # (h)', 1)], ["G8  convention 25(h)"]),
    ("G9: a letter after a bare suffix is a unit", [('    s = re.sub(r"^(\\d+[A-Z]?)\\s+(%s)\\s*,\\s*([A-Z])(?=\\s*(?:,|$))" % _alt(_SUFFIXES), r"\\1 \\2 \\3", s)  # (i)', '    s = s  # (i)', 1)], ["G9  convention 25(i)"]),
    ("G10: no UNIT_CAT rung in the triangle ranking", [('        lambda u: _squash(rk.get("UNIT_CAT", "")).upper() == _squash(R.rows[u].get("UNIT_CAT", "")).upper(),  # the same UNIT_CAT\n', "", 1)], ["G10 C6-15"]),
    ("G11: C6-11 reads the entered date", [('    return row.get("_cmp_" + dc, row.get(dc, "")).strip()', '    return row.get(dc, "").strip()', 1)], ["G11 C6-24"]),
    ("F1: P6 compares the entered date of an interpreted cell", [("    return (a.cdate, a.count) == (b.cdate, b.count)", "    return (a.date, a.count) == (b.date, b.count)", 1)], ["F1  C6-24"]),
    ("F1: stage events shared for ownership use the entered date", [('        return interp[1] if interp else rec.get(dc, "").strip()', '        return rec.get(dc, "").strip()', 1)], ["F1  C6-24"]),
]


class T0f4_C6Checks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ref = load_reference()
        cls.text = open(REF_PATH, encoding="utf-8").read()
        cls.base = c6_results(cls.ref)

    def test_every_check_holds(self):
        red = {n: d for n, (ok, d) in self.base.items() if not ok}
        self.assertEqual(red, {}, "\n" + "\n".join("%s: %s" % kv for kv in red.items()))

    def test_each_broken_copy_turns_its_checks_red(self):
        for i, (name, patches, must) in enumerate(C6_MUTATIONS):
            mod = load_reference_text(apply_mutation(self.text, patches), "c6_mutant_%d" % i)
            red = [n for n, (ok, _) in c6_results(mod).items() if not ok]
            for prefix in must:
                self.assertTrue(any(n.startswith(prefix) for n in red), "mutation %r left %r green" % (name, prefix))


class T0f4b_AddressParity(unittest.TestCase):
    """Convention 25 (a)-(i): the reference and the engine read every pair of `Convention25Tests.PAIRS` the same way."""

    def test_reference_and_engine_agree_on_every_pair(self):
        from runpy import run_path
        pairs = run_path(os.path.join(HERE, "test_c6_round3.py"))["Convention25Tests"].PAIRS
        spec = importlib.util.spec_from_file_location("engine_identity_parity", os.path.join(HERE, "..", "data-cleanup", "tablea2_parsefilter_repair.py"))
        engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(engine)
        ref = load_reference()
        for shape, a, b, want in pairs:
            self.assertEqual((ref.address_relation(a, b), engine.address_relation(a, b)), (want, want), (shape, a, b))


# --------------------------------------------------------------------------------------------
# T0f-3 (slice form): the reference's units lie within the T0e bounds that the shipped
# tests/reference/anchors.py computes (compute_anchors: UB, LB_in, LB_certain, required_keys, d1t_cap, r2_cap).
# No bound formula is restated here.  Runs on whole jurisdictions of tablea2.csv (a bound of a jurisdiction
# depends on that jurisdiction's records only) because the pre-filter dump does not exist before T7.
# --------------------------------------------------------------------------------------------

import collections
import csv
import json
import tempfile

ANCHORS_PATH = os.path.join(HERE, "reference", "anchors.py")
SLICE_JURISDICTIONS = ("FULLERTON", "ANAHEIM", "WALNUT", "PLACENTIA", "VACAVILLE", "GUADALUPE", "STANTON",
                       "KERMAN", "MAYWOOD", "SAN FERNANDO", "DUARTE", "YUCAIPA", "MURRIETA", "WOODLAND",
                       "SUISUN CITY", "HEMET", "CHINO")


def load_anchors():
    spec = importlib.util.spec_from_file_location("t0e_anchors_under_test", ANCHORS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def slice_records(csv_path, jurisdictions=SLICE_JURISDICTIONS):
    """-> (header, [(src, raw record)]) of the whole-record rows of the chosen jurisdictions (src = file position)."""
    csv.field_size_limit(2 ** 30)
    out = []
    with open(csv_path, newline="", encoding="utf-8", errors="replace") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        ij = header.index("JURIS_NAME")
        for pos, rec in enumerate(rd, 1):
            if len(rec) == len(header) and rec[ij] in jurisdictions:
                out.append((pos, rec))
    return header, out


def slice_checks(ref, A, a, R, header, rows_by_src):
    """-> (violations by check name, addback units by rule). Checks are the comparator's (anchor_check.run_checks):
    ordering, output <= UB, output >= LB_certain, output + addback >= LB_in, every S_R / S_Y cell present."""
    counted, groups = ref.counted_units(R)
    und_hi, und_lo = collections.Counter(), collections.Counter()
    for g in groups:
        for stage, years, lo, hi in g["stage_units"]:
            for y in years:
                und_hi[(y, stage)] += hi
            if len(years) == 1:
                und_lo[(next(iter(years)), stage)] += lo
    rule_units = collections.Counter()   # (date year, stage, rule) -> units of merged-away cells, as the log would hold
    for c in R.cells:
        if c.out in ("deduplicated", "blanked") and c.rule in ("d1t", "same_filing_one_date", "copy_field",
                                                                "granularity_subset") and c.dyear in A.YEARS:
            rule_units[(c.dyear, c.stage, c.rule)] += c.count
    viol = collections.defaultdict(list)
    if A.ordering_failures(a):
        viol["ordering"] = A.ordering_failures(a)
    pending = []
    for p in A.PAIRS:
        if counted[p] + und_lo[p] > a.UB[p]:
            viol["output<=UB"].append((p, counted[p], und_lo[p], a.UB[p]))
        if counted[p] + und_hi[p] < a.LB_certain[p]:
            viol["output>=LB_certain"].append((p, counted[p], und_hi[p], a.LB_certain[p]))
        gran = rule_units[(p[0], p[1], "granularity_subset")]
        if gran:
            pending.append(p)   # the comparator reads the T0b-4 cap file here; none exists yet
            continue
        d1t = min(rule_units[(p[0], p[1], "d1t")], a.d1t_cap[p])
        r2 = min(rule_units[(p[0], p[1], "same_filing_one_date")], a.r2_cap[p])
        if counted[p] + und_hi[p] + d1t + r2 < a.LB_in[p]:
            viol["output+addback>=LB_in"].append((p, counted[p], und_hi[p], d1t, r2, a.LB_in[p],
                                                  "copy_field units %d" % rule_units[(p[0], p[1], "copy_field")]))
    ix = {h: i for i, h in enumerate(header)}
    found = set()
    for c in R.cells:
        if c.status == "undet" or (c.status == "settled" and c.out in ("kept", "relocated")):
            row = rows_by_src[c.src]
            found.add(A.cell_key(row, ix, c.stage, c.date, c.count, c.dest if c.dest is not None else c.dyear))
            if c.status == "undet" and c.dyear is not None:
                found.add(A.cell_key(row, ix, c.stage, c.date, c.count, c.dyear))
    for kind in ("S_R", "S_Y"):
        miss = [k for k, v in a.required_keys.items() if v == kind and k not in found]
        if miss:
            viol[kind + "_cell_missing"] = miss
    return viol, pending, rule_units


NEVER_RELOCATE = [('return ("relocate", c.dyear, "conflict_all_off_year", "J1", [], None)', 'return ("blank", None, "conflict_all_off_year", "J1", [], None)', 1),
                  ('return ("relocate", c.dyear, "stale_carrier", "", [], None)', 'return ("blank", None, "stale_carrier", "", [], None)', 1),
                  ('return ("relocate", c.dyear, "only_record", "", [], None)', 'return ("blank", None, "only_record", "", [], None)', 1)]


@unittest.skipUnless(os.environ.get("T0F3_SLICE"), "set T0F3_SLICE=1 (reads tablea2.csv, heavy: run through tools/guard.sh)")
class T0f3_SliceBounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(HERE)
        cls.ref = load_reference()
        cls.A = load_anchors()
        cls.header, recs = slice_records(os.path.join(root, "tablea2.csv"))
        cls.rows = []
        cls.rows_by_src = {}
        for src, rec in recs:
            r = dict(zip(cls.header, rec))
            r["src"] = src
            cls.rows.append(r)
            cls.rows_by_src[src] = rec
        with tempfile.TemporaryDirectory() as d:
            tmp = os.path.join(d, "slice.csv")
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(cls.header)
                w.writerows(rec for _, rec in recs)
            cls.a = cls.A.compute_anchors(tmp)
        corr = json.load(open(os.path.join(root, "data-cleanup", "reference", "date_corrections.json"), encoding="utf-8"))
        cls.corr = [e for e in corr if e["JURIS_NAME"] in SLICE_JURISDICTIONS]
        cls.disamb = cls.ref.load_disambiguation(os.path.join(root, "data-cleanup", "reference", "disambiguation_cases.json"))
        cls.text = open(REF_PATH, encoding="utf-8").read()

    def _run(self, mod):
        return mod.run([dict(r) for r in self.rows], self.disamb, self.corr, p7_mode="on", strict_dates=False)

    def _viol(self, mod=None):
        mod = mod or self.ref
        return slice_checks(mod, self.A, self.a, self._run(mod), self.header, self.rows_by_src)

    def test_anchors_ran_on_the_slice(self):
        print("\nslice records %d, anchors.records %d, required cells S_R %d S_Y %d, d1t pairs %d, r2 groups %d"
              % (len(self.rows), self.a.records, self.a.S_R_cells, self.a.S_Y_cells, self.a.d1t_pairs, self.a.r2_groups))
        self.assertEqual(self.a.records, len(self.rows))
        self.assertGreater(len(self.a.required_keys), 0)

    def test_reference_lies_within_the_anchor_bounds(self):
        viol, pending, rules = self._viol()
        print("\nviolations: %r" % {k: len(v) for k, v in viol.items()})
        print("pairs pending the T0b-4 cap file (granularity_subset units present): %d" % len(pending))
        for k in ("ordering", "output<=UB", "output>=LB_certain", "output+addback>=LB_in", "S_R_cell_missing", "S_Y_cell_missing"):
            self.assertEqual(viol.get(k, []), [], k)

    def test_never_relocate_variant_fails(self):
        mod = load_reference_text(apply_mutation(self.text, NEVER_RELOCATE), "reference_never_relocate")
        viol, _, _ = slice_checks(mod, self.A, self.a, self._run(mod), self.header, self.rows_by_src)
        print("\nnever-relocate violations: %r" % {k: len(v) for k, v in viol.items()})
        self.assertGreater(len(viol.get("S_R_cell_missing", [])), 0)
        self.assertGreater(len(viol.get("output+addback>=LB_in", [])), 0)


if __name__ == "__main__":
    unittest.main()
