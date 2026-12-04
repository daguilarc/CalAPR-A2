"""Checks for the C6 reference fixes (openspec rows C6-1..C6-5, R-2, J3, address conventions 1 and 9-12, items 4, 6, 7).

`build(ref)` returns [(name, check)] for a loaded reference module; a check returns (ok, detail).  Every expected value
was written from the rule text before the reference was changed.  Loaded by path from tests/test_stage_rules_reference.py
and from archive/evidence-2026-11-29/c6_fixes/reference/c6_reference_fixtures.py; it imports only the standard library.
"""


def build(ref):
    COLS = ("JURIS_NAME CNTY_NAME YEAR PRIOR_APN APN STREET_ADDRESS PROJECT_NAME JURS_TRACKING_ID UNIT_CAT TENURE "
            "ENT_APPROVE_DT1 NO_ENTITLEMENTS BP_ISSUE_DT1 NO_BUILDING_PERMITS CO_ISSUE_DT1 NO_OTHER_FORMS_OF_READINESS "
            "NOTES FIN_ASSIST_NAME LATITUDE LONGITUDE STD_ADDRESS SCORE").split()
    P, E, C = "permit", "entitlement", "completion"


    def mk(src, year, trk="", addr="", apn="", prior="", proj="", cat="SFD", ten="Owner", ent=None, bp=None, co=None,
           notes="", fin="", lat="", lon="", juris="TESTVILLE"):
        r = {c: "" for c in COLS}
        r.update(JURIS_NAME=juris, CNTY_NAME="Test", YEAR=str(year), APN=apn, PRIOR_APN=prior, STREET_ADDRESS=addr,
                 PROJECT_NAME=proj, JURS_TRACKING_ID=trk, UNIT_CAT=cat, TENURE=ten, NOTES=notes, FIN_ASSIST_NAME=fin,
                 LATITUDE=lat, LONGITUDE=lon)
        for (dcol, ccol), v in ((("ENT_APPROVE_DT1", "NO_ENTITLEMENTS"), ent),
                                (("BP_ISSUE_DT1", "NO_BUILDING_PERMITS"), bp),
                                (("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS"), co)):
            if v is not None:
                r[dcol], r[ccol] = v[0], str(v[1])
            else:
                r[ccol] = "0"
        r["src"] = src
        return r


    def entry(a, b, stage, verdict):
        dc, cc = ref.STAGE_COLS[stage]

        def side(r):
            return {"filing_year": r["YEAR"], "street_address": r["STREET_ADDRESS"], "apn": r["APN"],
                    "jurs_tracking_id": r["JURS_TRACKING_ID"], "project_name": r["PROJECT_NAME"],
                    "unit_cat": r["UNIT_CAT"], "tenure": r["TENURE"], "stage_date": r[dc],
                    "stage_count": r[cc], "notes": r["NOTES"]}
        return {"juris": a["JURIS_NAME"], "stage": stage, "case": side(a), "partner": side(b), "verdict": verdict}


    def run(rows, entries=(), p7="off"):
        return ref.run(rows, ref.Disambiguation(entries), (), p7)


    def units(R):
        cnt, _ = ref.counted_units(R)
        return {k: v for k, v in cnt.items() if v}


    def cell_outs(R):
        return {c.key(): ref.cell_outcome(c) for c in R.cells}


    def row_outs(R):
        """Row outcome per src; a row with no recorded outcome is kept."""
        out = {}
        for s in R.rows:
            o = R.row_out.get(s, {"outcome": "kept", "flags": set()})
            out[s] = ("flagged:" + "+".join(sorted(o["flags"]))) if (o["outcome"] == "kept" and o["flags"]) else o["outcome"]
        return out


    CHECKS = []


    def check(name):
        def deco(fn):
            CHECKS.append((name, fn))
            return fn
        return deco


    def expect(label, got, want):
        return (got == want, "%s: got %r want %r" % (label, got, want))


    def all_ok(results):
        bad = [d for ok, d in results if not ok]
        return (not bad, "; ".join(bad) if bad else "%d assertions" % len(results))


    # ---- C (J3): letters-only prefix glued to digits is formatting -------------------------------
    def permit_rel(t1, t2, p1="", p2=""):
        return ref.permit_relation(mk(1, 2021, trk=t1, proj=p1), mk(2, 2021, trk=t2, proj=p2), ref.Ctx())


    @check("C   J3 letters-only prefix: BFT20-0156=BF20-0156, BLDG-24386=24386, BP49946-18rev=49946-18rev (+SRP/SPR, BCB/BB)")
    def _():
        eq = [("BFT20-0156", "BF20-0156"), ("BLDG-24386", "24386"), ("BP49946-18rev", "49946-18rev"),
              ("SRP-01774-2020", "SPR-01774-2020"), ("BCB1718826", "BB1718826")]
        return all_ok([expect(a + "~" + b, permit_rel(a, b), "equal") for a, b in eq])


    @check("C   control: different digits still differ (B21-1001/B21-1002, B22-0591/B22-0592, 49946-18/49946-19)")
    def _():
        ne = [("B21-1001", "B21-1002"), ("B22-0591", "B22-0592"), ("BP49946-18rev", "49946-19rev")]
        return all_ok([expect(a + "~" + b, permit_rel(a, b), "differs") for a, b in ne])


    # ---- I: one_unit entry, same filing, two dates ---------------------------------------------------
    def riverside(stage, d1, d2, notes=("", ""), extra_row2=None):
        kw = lambda d: {"bp": (d, 1)} if stage == P else {"co": (d, 1)}
        a = mk(1, 2020, addr="55800 SAN PIERRE RD", apn="517144014", notes=notes[0], **kw(d1))
        b = mk(2, 2020, addr="55800 SAN PIERRE RD", apn="517144014", notes=notes[1], **kw(d2))
        if extra_row2:
            b[extra_row2[0]], b[extra_row2[1]] = extra_row2[2], str(extra_row2[3])
        return a, b


    @check("I   one_unit entry, permit dates 2020-01-06 / 2020-12-24 in one filing: one unit, second copy merged (R-2 first copy)")
    def _():
        a, b = riverside(P, "2020-01-06", "2020-12-24")
        R = run([a, b], [entry(a, b, P, "one_unit")])
        return all_ok([expect("units", units(R), {(2020, P): 1}), expect("rows", row_outs(R), {1: "kept", 2: "deduplicated"}),
                       expect("cells", cell_outs(R), {(1, P): "kept", (2, P): "deduplicated"})])


    @check("I   one_unit entry, completion dates 2020-08-12 / 2020-08-13 (Key Lime Blvd shape, D1t): one unit")
    def _():
        a, b = riverside(C, "2020-08-12", "2020-08-13")
        R = run([a, b], [entry(a, b, C, "one_unit")])
        return all_ok([expect("units", units(R), {(2020, C): 1}), expect("rows", row_outs(R), {1: "kept", 2: "deduplicated"})])


    @check("I   one_unit entry, rows also differ in NOTES and row 2 holds another cell: only the date cell merges")
    def _():
        a, b = riverside(P, "2020-01-06", "2020-12-24", notes=("x", "y"), extra_row2=("CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS", "2020-12-30", 1))
        b["CO_ISSUE_DT1"] = "2020-12-30"
        R = run([a, b], [entry(a, b, P, "one_unit")])
        return all_ok([expect("units", units(R), {(2020, P): 1, (2020, C): 1}),
                       expect("cells", cell_outs(R), {(1, P): "kept", (2, P): "deduplicated", (2, C): "kept"})])


    @check("I   one_unit entry, both dates agreed by different filings and no filing shows two records: survivor order picks the in-year date")
    def _():
        a = mk(1, 2021, addr="9 RIVER RD", apn="123456789", bp=("2020-05-01", 1))
        b = mk(2, 2021, addr="9 RIVER RD", apn="123456789", bp=("2021-06-01", 1))
        c = mk(3, 2022, addr="9 RIVER RD", apn="123456789", bp=("2020-05-01", 1))
        d = mk(4, 2023, addr="9 RIVER RD", apn="123456789", bp=("2021-06-01", 1))
        R = run([a, b, c, d], [entry(a, b, P, "one_unit")])
        return all_ok([expect("units", units(R), {(2021, P): 1}),
                       expect("rows", {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "deduplicated", 2: "kept"})])


    @check("I   control: two_units entry keeps both dates (2 units)")
    def _():
        a, b = riverside(P, "2020-01-06", "2020-12-24")
        R = run([a, b], [entry(a, b, P, "two_units")])
        return expect("units", units(R), {(2020, P): 2})


    @check("I   control: no entry, same pair merges")
    def _():
        a, b = riverside(P, "2020-01-06", "2020-12-24")
        return expect("units", units(run([a, b])), {(2020, P): 1})


    # ---- J: designators Lot 80 and #Lot 80 -------------------------------------------------------------
    @check("J   address: `Unit:Lot 80`, `Lot 80`, `#Lot 80` are equal; Lot 80 vs Lot 81 is unit_ne")
    def _():
        base = "30114 Pinetree Court"
        t1, t2 = base + " Unit:Lot 80\nCastaic, CA 91384", base + " #Lot 80, Castaic CA 91384"
        ar = ref.address_relation
        return all_ok([expect("Unit:Lot 80 / #Lot 80", ar(t1, t2), "eq"), expect("Lot 80 / #Lot 80", ar(base + " Lot 80", t2), "eq"),
                       expect("Lot 80 / Lot 81", ar(base + " Lot 80", base + " Lot 81"), "unit_ne"),
                       expect("UNIT: UNIT A / UNIT A", ar("5 OAK ST UNIT: UNIT A", "5 OAK ST UNIT A"), "eq")])


    @check("J   survivor among identical rows: the copy whose coordinate pair recurs in another filing (Pinetree Ct Lot 80 shape)")
    def _():
        kw = dict(trk="RPPL2024001666", proj="PRJ2024-001114", apn="2866071009")
        r1 = mk(1, 2024, addr="30114 Pinetree Court Unit:Lot 80\nCastaic, CA 91384", ent=("2024-04-16", 1), bp=("2024-04-02", 1), lat="34.47", lon="-118.63", **kw)
        r2 = mk(2, 2024, addr="30114 Pinetree Court Unit:Lot 80\nCastaic, CA 91384", ent=("2024-04-16", 1), bp=("2024-04-02", 1), lat="34.46", lon="-118.60", **kw)
        r3 = mk(3, 2025, addr="30114 Pinetree Court #Lot 80, Castaic CA 91384", co=("2025-01-10", 1), lat="34.46", lon="-118.60", **kw)
        R = run([r1, r2, r3])
        return expect("rows", {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "deduplicated", 2: "kept"})


    # ---- N: APN validity, no length gate ------------------------------------------------------------------
    @check("N   APN `22197` and `47287` are ok (no length gate); vs other parcels they differ")
    def _():
        pr = ref.parcel_relation
        return all_ok([expect("state 22197", ref._apn_state("22197")[0], "ok"), expect("state 47287", ref._apn_state("47287")[0], "ok"),
                       expect("22197 vs 460-410-004", pr("22197", "22197", "460-410-004", "460-410-004"), "differs"),
                       expect("47287 vs 5629-006-018", pr("47287", "47287", "5629-006-018", "5629-006-018"), "differs"),
                       expect("22197 vs 22197", pr("22197", "", "22197", ""), "equal")])


    @check("N   all-zero APN stays missing without the length gate (openspec item 6)")
    def _():
        return all_ok([expect(v, ref._apn_state(v)[0], "missing") for v in ("0", "0000-000-00", "000-000-000", "00000BMHP")]
                      + [expect("all-zero vs all-zero", ref.parcel_relation("0", "", "0", ""), "missing")])


    @check("N   Hemet `22197` copy still merges: APN only (T3-8a shape) and with the mirrored PRIOR_APN (data shape of src 708067)")
    def _():
        out = []
        for prior_bad, prior_ok in (("", ""), ("22197", "460-410-004")):
            a = mk(1, 2025, trk="SFR", proj="B2404-095", apn="22197", prior=prior_bad, addr="5343 AMARYLLIS ST.", bp=("2025-02-01", 1))
            b = mk(2, 2025, trk="SFR", proj="B2404-095", apn="460-410-004", prior=prior_ok, addr="5343 AMARYLLIS ST.", bp=("2025-02-01", 1))
            R = run([a, b])
            out += [expect("prior=%r rows" % prior_bad, row_outs(R), {1: "deduplicated", 2: "kept"}),
                    expect("prior=%r typos" % prior_bad, [(t["src"], t["column"]) for t in R.typos], [(1, "APN")])]
        return all_ok(out)


    # ---- C6-1: copies of any one blank column --------------------------------------------------------------
    @check("C6-1 copies: blank NOTES, PRIOR_APN, PROJECT_NAME, FIN_ASSIST_NAME, tracking id each merge into the intact row")
    def _():
        out = []
        for i, (col, key) in enumerate((("NOTES", "notes"), ("PRIOR_APN", "prior"), ("PROJECT_NAME", "proj"),
                                        ("FIN_ASSIST_NAME", "fin"), ("JURS_TRACKING_ID", "trk"))):
            kw = dict(trk="B21-9%03d" % i, addr="%d CEDAR ST" % (90 + i), apn="555111222", prior="555-111-222", proj="PROJ A",
                      notes="N", fin="CDBG", bp=("2021-05-01", 1))
            a, b = mk(1, 2021, **kw), mk(2, 2021, **dict(kw, **{key: ""}))
            R = run([a, b])
            out += [expect(col + " units", units(R), {(2021, P): 1}), expect(col + " rows", row_outs(R), {1: "kept", 2: "deduplicated"}),
                    expect(col + " typos", [(t["src"], t["column"]) for t in R.typos], [(2, col)])]
        return all_ok(out)


    # ---- C6-2: disjoint tracking keys; PROJECT_NAME id is equality evidence only --------------------------
    @check("C6-2 disjoint tracking ids differ even when one PROJECT_NAME holds the other's id (RES22-00835+ADU22-00019 vs ADU22-00019)")
    def _():
        return all_ok([expect("B-shape", permit_rel("RES22-00835", "ADU22-00019", p1="ADU22-00019"), "differs"),
                       expect("B-shape 2", permit_rel("BIR25-010904", "ADU42-24", p1="Young ADU42-24"), "differs"),
                       expect("plain disjoint", permit_rel("B21-1", "B21-2"), "differs")])


    @check("C6-2 a PROJECT_NAME id counts only when a tracking id is missing, and then only as equality evidence")
    def _():
        return all_ok([expect("A-shape disjoint -> missing", permit_rel("BS2202605", "", p2="PL2103565"), "missing"),
                       expect("project id = other's tracking -> equal", permit_rel("", "PL2103565", p1="PL2103565"), "equal"),
                       expect("both no tracking, equal project ids -> equal", permit_rel("", "", p1="PL2103565", p2="PL2103565"), "equal"),
                       expect("both no tracking, disjoint project ids -> missing", permit_rel("", "", p1="PL2103565", p2="PL2103566"), "missing"),
                       expect("equal tracking -> equal", permit_rel("B21-1", "B21-1", p1="X1111111"), "equal")])


    @check("C6-2 relate(): disjoint tracking keys in one filing -> TWO_UNITS with permit_differs (Addresses linked)")
    def _():
        a, b = mk(1, 2021, trk="B21-1", addr="1 A ST"), mk(2, 2021, trk="B21-2", addr="1 A ST")
        rel = ref.relate(a, b, ref.Ctx())
        return all_ok([expect("verdict", rel.verdict, "TWO_UNITS"), expect("evidence", sorted(rel.evidence), ["both_in_filing", "permit_differs"])])


    # ---- C6-3: a project number is not a usable permit for R3 ----------------------------------------------
    @check("C6-3 identical rows whose only id is a project number and whose address has no house number: one unit per row, flagged")
    def _():
        same = dict(trk="19952", addr="999999 SEE DESCRIPTION", bp=("2021-05-01", 1))
        rows = [mk(1, 2021, **same), mk(2, 2021, **same),
                mk(3, 2021, trk="19952", addr="10 OAK ST", bp=("2021-06-01", 1)),
                mk(4, 2021, trk="19952", addr="20 ELM ST", bp=("2021-07-01", 1))]
        R = run(rows)
        return all_ok([expect("rows", {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "flagged:unlabeled_identical_row", 2: "flagged:unlabeled_identical_row"}),
                       expect("units", units(R), {(2021, P): 4})])


    @check("C6-3 control: identical rows with a non-project permit id still deduplicate; with a street address still deduplicate")
    def _():
        same = dict(trk="B21-5", addr="999999 SEE DESCRIPTION", bp=("2021-05-01", 1))
        R1 = run([mk(1, 2021, **same), mk(2, 2021, **same)])
        same2 = dict(trk="19952", addr="5 OAK ST", bp=("2021-05-01", 1))
        R2 = run([mk(1, 2021, **same2), mk(2, 2021, **same2), mk(3, 2021, trk="19952", addr="20 ELM ST", bp=("2021-06-01", 1))])
        return all_ok([expect("permit", units(R1), {(2021, P): 1}), expect("address", {k: v for k, v in units(R2).items()}, {(2021, P): 2})])


    # ---- C6-4: R7 links only cells of one (jurisdiction, county, stage, date) event --------------------------
    @check("C6-4 R7: a record holding another stage links nothing across events (project row 3 + unit row 1 reached only through it)")
    def _():
        p = mk(1, 2021, addr="1 A ST", proj="ALPHA 1", bp=("2021-05-01", 3))
        b = mk(2, 2021, addr="5 B ST", proj="ALPHA 1", apn="111-111-111", ent=("2021-02-01", 1))
        u = mk(3, 2022, addr="7 B ST", apn="111-111-111", bp=("2021-05-01", 1))
        R = run([p, b, u], p7="on")
        return all_ok([expect("units", units(R), {(2021, P): 4, (2021, E): 1}),
                       expect("U cell", cell_outs(R)[(3, P)], "relocated:2021")])


    @check("C6-4 control: the same project row and unit row linked by one shared PROJECT_NAME inside one event: R7 applies")
    def _():
        p = mk(1, 2021, addr="1 A ST", proj="ALPHA 1", bp=("2021-05-01", 3))
        u = mk(3, 2022, addr="7 B ST", proj="ALPHA 1", bp=("2021-05-01", 1))
        R = run([p, u], p7="on")
        return all_ok([expect("units", units(R), {(2021, P): 3}), expect("U cell", cell_outs(R)[(3, P)], "blanked")])


    # ---- C6-5: unit rows are count-1 rows ------------------------------------------------------------------
    def flags_of(R, src, stage):
        return [c.flags for c in R.cells if c.key() == (src, stage)][0]


    @check("C6-5 flag fires when count-1 rows (5) exceed the project total (3); the larger total is kept")
    def _():
        p = mk(1, 2021, addr="1 A ST", proj="ALPHA 1", bp=("2021-05-01", 3))
        us = [mk(10 + i, 2022, addr="%d A ST" % (11 + i), proj="ALPHA 1", bp=("2021-05-01", 1)) for i in range(5)]
        R = run([p] + us, p7="on")
        return all_ok([expect("units", units(R), {(2021, P): 5}), expect("flag", "granularity_unit_sum_exceeds_project" in flags_of(R, 10, P), True)])


    @check("C6-20 R7 does not merge project rows: a project row of 4 and two of 3 at one stage and date are all counted (identity relates them), no flag")
    def _():
        p = mk(1, 2021, addr="1 A ST", proj="ALPHA 1", bp=("2021-05-01", 4))
        big = [mk(10, 2022, addr="11 A ST", proj="ALPHA 1", bp=("2021-05-01", 3)), mk(11, 2022, addr="12 A ST", proj="ALPHA 1", bp=("2021-05-01", 3))]
        R = run([p] + big, p7="on")
        return all_ok([expect("units", units(R), {(2021, P): 10}), expect("flag", "granularity_unit_sum_exceeds_project" in flags_of(R, 10, P), False)])

    @check("C6-5 no flag when count-1 rows (2) stay within the project total (3)")
    def _():
        p = mk(1, 2021, addr="1 A ST", proj="ALPHA 1", bp=("2021-05-01", 3))
        us = [mk(10 + i, 2022, addr="%d A ST" % (11 + i), proj="ALPHA 1", bp=("2021-05-01", 1)) for i in range(2)]
        R = run([p] + us, p7="on")
        return all_ok([expect("units", units(R), {(2021, P): 3}), expect("flag", any("granularity_unit_sum_exceeds_project" in c.flags for c in R.cells), False)])


    # ---- Address conventions 9-12 and E ---------------------------------------------------------------------
    @check("9   fraction: `5418 1/2 W SMILEY DR` ne `5418 W SMILEY DR`; both held by range `5418-5418 1/2 W SMILEY DR`")
    def _():
        f, plain, rng = "5418 1/2 W SMILEY DR", "5418 W SMILEY DR", "5418-5418 1/2 W SMILEY DR"
        pf = ref.parse_address(f)
        return all_ok([expect("frac house number", (pf["nums"], pf["core"]), (("5418 1/2",), ("SMILEY",))),
                       expect("range numbers", ref.parse_address(rng)["nums"], ("5418", "5418 1/2")),
                       expect("frac/plain", ref.address_relation(f, plain), "ne"), expect("frac/frac", ref.address_relation(f, f), "eq"),
                       expect("range holds frac", ref._range_linked(f, rng), True), expect("range holds plain", ref._range_linked(plain, rng), True),
                       expect("control 12-16 holds 14", ref._range_linked("14 MAIN ST", "12-16 MAIN ST"), True),
                       expect("control 12-16 not 17", ref._range_linked("17 MAIN ST", "12-16 MAIN ST"), False)])


    @check("10  trailing bare number after a street name is a designator (unit_ne / umiss / eq with #131)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("131/128", ar("11475 CENTRAL AVE 131", "11475 CENTRAL AVE 128"), "unit_ne"),
                       expect("131/none", ar("11475 CENTRAL AVE 131", "11475 CENTRAL AVE"), "umiss"),
                       expect("131/#131", ar("11475 CENTRAL AVE 131", "11475 CENTRAL AVE #131"), "eq")])


    @check("11  `15977-A SHANNON RD` is house number 15977 with designator A (umiss vs `15977 SHANNON`); `12770Torch St` = `12770 TORCH ST`")
    def _():
        ar = ref.address_relation
        return all_ok([expect("15977-A / 15977 SHANNON", ar("15977-A SHANNON Rd", "15977 SHANNON"), "umiss"),
                       expect("15977-A / 15977-B", ar("15977-A SHANNON RD", "15977-B SHANNON RD"), "unit_ne"),
                       expect("15977-A / #A", ar("15977-A SHANNON RD", "15977 SHANNON RD #A"), "eq"),
                       expect("12770Torch", ar("12770Torch St", "12770 TORCH ST"), "eq"),
                       expect("123A: the glued letter is a unit letter (25b)", ar("123A MAIN ST", "123 MAIN ST"), "umiss"),
                       expect("12-16 range kept", ref.parse_address("12-16 MAIN ST")["nums"], ("12", "16"))])


    @check("12/E a number alone or a place name with no street is missing (m): `135`/`107`, `2905`/`2905 GREFF RD`, NORTH RICHMOND, `Palisades Tract`")
    def _():
        ar = ref.address_relation
        return all_ok([expect("135/107", ar("135", "107"), "m"), expect("2905/2905 GREFF RD", ar("2905", "2905 GREFF RD"), "m"),
                       expect("NORTH RICHMOND", ar("NORTH RICHMOND", "NORTH RICHMOND"), "m"),
                       expect("USFS Palisades Tract", ar("225 Palisades Tract", "USFS Palisades Tract #24"), "m"),
                       expect("Junipero 2 NW 3rd names no street: missing, so m against anything", ar("Junipero 2 NW 3rd", "Junipero Street 2NW of 3rd Avenue"), "m"),
                       expect("control: two house-number streets differ", ar("135 OAK ST", "107 OAK ST"), "ne")])



    # ---- follow-up: convention 1 (intersections), items 4/7 (street without house number), item 6 (APN), item 3, `#` ----
    @check("F1  intersections are addresses (convention 1): either order, corner qualifiers, AND/&/AT/@")
    def _():
        ar = ref.address_relation
        return all_ok([expect("order", ar("LIMONITE AVE AND SCHOLAR WAY", "SCHOLAR WAY & LIMONITE AVE"), "eq"),
                       expect("SEC", ar("SEC Limonite Ave and Scholar Way", "Limonite Ave and Scholar Way"), "eq"),
                       expect("SE Corner", ar("SE Corner Lincoln Ave & 1st St", "SEC Lincoln Ave & 1st St"), "eq"),
                       expect("NEC period", ar("NEC Katella Ave. & Enterprise Dr.", "Enterprise Dr and Katella Ave"), "eq"),
                       expect("AT vs @", ar("Sheldon Rd at Power Inn Rd", "Sheldon Rd @ Power Inn Rd"), "eq"),
                       expect("different crossings", ar("Limonite Ave and Scholar Way", "Limonite Ave and Archibald Ave"), "ne"),
                       expect("relative position", ar("NE of Victor Street and Verbena Road", "Verbena Road and Victor Street"), "ne"),
                       expect("unit designation", ar("El Dorado Street & Childs Avenue Unit B", "El Dorado Street & Childs Avenue Unit C"), "ne"),
                       expect("same unit", ar("El Dorado Street & Childs Avenue Unit B", "El Dorado Street & Childs Avenue Unit B"), "eq"),
                       expect("locality", ar("Old Road and Magic Mountain Parkway, Calabasas", "Old Road and Magic Mountain Parkway, Valencia, CA"), "ne"),
                       expect("one suffix word stays missing", ar("MAIN ST & 5TH", "MAIN ST & 5TH"), "m"),
                       expect("crossing vs house address", ar("Limonite Ave and Scholar Way", "5 LIMONITE AVE"), "ne"),
                       expect("range 12&14 still a number list", ref.parse_address("12&14 MAIN ST")["nums"], ("12", "14")),
                       expect("house-led text is no crossing", ref.parse_address("10 OAK ST AND 12 OAK ST")["core"][0], "OAK")])

    @check("F2  a street name with a suffix and no house number compares on normalized text (items 4 and 7); labels and places stay missing")
    def _():
        ar = ref.address_relation
        return all_ok([expect("5TH ST/5TH STREET", ar("5TH ST", "5TH STREET"), "eq"),
                       expect("5TH/6TH", ar("5TH ST", "6TH ST"), "ne"),
                       expect("NEEDHAM LOT 7", ar("NEEDHAM AVENUE LOT 7", "NEEDHAM AVE LOT 7"), "eq"),
                       expect("LOT 5 missing", ar("LOT 5", "LOT 5"), "m"),
                       expect("street text with no digit is missing (item 1): Valley Boulevard", ar("Valley Boulevard", "Valley Boulevard"), "m"),
                       expect("Fuerte Dr / Fuerte Drive", ar("Fuerte Dr", "Fuerte Drive"), "m"),
                       expect("zip and city tail do not count as the digit", ar("OCEAN MEADOWS LN, GOLETA, CA 93117", "OCEAN MEADOWS LN, GOLETA, CA 93117"), "m"),
                       expect("digit-free intersection stays an address (convention 1)", ar("LIMONITE AVE AND SCHOLAR WAY", "SCHOLAR WAY & LIMONITE AVE"), "eq"),
                       expect("numbered street with locality tail", ar("5TH ST, GOLETA, CA 93117", "5TH STREET, GOLETA, CA 93117"), "eq"),
                       expect("numbered street, other zip", ar("5TH ST, GOLETA, CA 93117", "5TH ST, GOLETA, CA 93118"), "ne"),
                       expect("lot on a numberless street: the other side has no digit, so missing", ar("NEEDHAM AVENUE LOT 7", "NEEDHAM AVE"), "m"),
                       expect("lot 7 vs lot 8", ar("NEEDHAM AVENUE LOT 7", "NEEDHAM AVE LOT 8"), "ne"),
                       expect("HWY without digit", ar("HWY, HESPERIA", "HWY, HESPERIA"), "m"),
                       expect("highway", ar("HWY 173, HESPERIA", "HIGHWAY 173, HESPERIA"), "eq"),
                       expect("Unit then street", ar("Unit #86, 388 Water Lily St", "Unit #86, 388 Water Lily St"), "eq"),
                       expect("place name missing", ar("NORTH RICHMOND", "NORTH RICHMOND"), "m"),
                       expect("5TH is not house number 5", ref.parse_address("5TH ST")["nums"] != ("5",), True),
                       expect("house number kept: 5 TH ST", ref.parse_address("585SLYONST")["nums"], ("585",))])

    @check("F3  APN item 6: exponent text, designator words, street words read unknown; prefixed and suffixed parcels stay ok")
    def _():
        st = lambda v: ref._apn_state(v)[0]
        unknown = ("1.05739E+12", "TBDLOT4", "(lot 11)", "Lot 20", "915 HARVEST", "Tract 3066")
        ok = ("T0000023456", "Z6452000", "TP20132010000", "363-570-11s", "460-410-004")
        return all_ok([expect(v, st(v), "unknown") for v in unknown] + [expect(v, st(v), "ok") for v in ok]
                      + [expect("digitless", st("Pending"), "missing"), expect("relation", ref.parcel_relation("TBDLOT4", "", "460-410-004", ""), "unknown")])

    @check("F3  a copy whose APN is damaged (TBDLOT4) merges into the intact row and the field is logged")
    def _():
        a = mk(1, 2021, trk="B21-7001", addr="70 BIRCH ST", apn="460-410-004", bp=("2021-05-01", 1))
        b = mk(2, 2021, trk="B21-7001", addr="70 BIRCH ST", apn="TBDLOT4", bp=("2021-05-01", 1))
        R = run([a, b])
        return all_ok([expect("rows", row_outs(R), {1: "kept", 2: "deduplicated"}), expect("typos", [(x["src"], x["column"]) for x in R.typos], [(2, "APN")])])

    @check("F4  item 3: a project number in any filing of a jurisdiction is one in every filing (the relation context too)")
    def _():
        rows = [mk(1, 2021, trk="B21-5000", addr="1 A ST", bp=("2021-05-01", 1)), mk(2, 2021, trk="B21-5000", addr="2 B ST", bp=("2021-05-01", 1)),
                mk(3, 2022, trk="B21-5000", addr="3 C ST", bp=("2021-05-01", 1)), mk(4, 2022, trk="B21-5000", addr="3 C ST", bp=("2021-05-01", 1)),
                mk(5, 2022, trk="B21-5000", addr="9 Z ST", bp=("2021-05-01", 1), juris="OTHERTOWN")]
        ctx = ref.build_context(rows)
        R = run(rows)
        return all_ok([expect("2022 row holds no permit", ref.effective_tokens(rows[2], ctx)[0], []),
                       expect("other jurisdiction unaffected", len(ref.effective_tokens(rows[4], ctx)[0]), 1),
                       expect("rows 3,4 (identical, project number only, address with house number) deduplicate", row_outs(R)[4], "deduplicated")])

    @check("F5  `APT #5` equals `#5` and `Apt 5`; the `#` is not part of the designator")
    def _():
        ar = ref.address_relation
        return all_ok([expect("APT #5 / #5", ar("5 OAK ST APT #5", "5 OAK ST #5"), "eq"), expect("APT #5 / APT 5", ar("5 OAK ST APT #5", "5 OAK ST APT 5"), "eq"),
                       expect("APT #5 / #6", ar("5 OAK ST APT #5", "5 OAK ST #6"), "unit_ne"),
                       expect("the # is no part of the identifier", ref.parse_address("5 OAK ST APT #5")["unit"], (("UNIT", "5"),)),
                       expect("hyphen before a designator word does not crash", ref.parse_address("10 MAIN ST -BUILDING 5")["unit"], (("BLDG", "5"),))])

    @check("F6  convention 12: relative-position text with a street compares on its full description (P1 ruling 2026-11-28); no street stays m")
    def _():
        ar = ref.address_relation
        return all_ok([expect("same description, abbreviated suffix", ar("Junipero Street 2NW of 3rd Avenue", "Junipero Street 2NW of 3rd Ave"), "eq"),
                       expect("different relative position", ar("Junipero Street 2NW of 3rd Avenue", "Junipero Street 3NW of 3rd Avenue"), "ne"),
                       expect("relative vs bare street (digit-bearing)", ar("NE of 5TH Street", "5TH Street"), "ne"),
                       expect("digit-free street text is missing even when relative", ar("NE of Victor Street", "Victor Street"), "m"),
                       expect("corner text without two suffix words names no street", ar("SEC Lincoln & 1st", "SE Corner Lincoln & 1st"), "m"),
                       expect("place name with house number but no street", ar("225 Palisades Tract", "USFS Palisades Tract #24"), "m")])

    @check("F7  convention 10: a trailing number is a designator only with at most 3 digits (a zip after the street is not)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("131 is a designator", ar("11475 CENTRAL AVE 131", "11475 CENTRAL AVE"), "umiss"),
                       expect("zip 91384 is not", ar("11475 CENTRAL AVE 91384", "11475 CENTRAL AVE"), "eq"),
                       expect("4 digits is not", ar("11475 CENTRAL AVE 1234", "11475 CENTRAL AVE"), "eq"),
                       expect("131 vs 128", ar("11475 CENTRAL AVE 131", "11475 CENTRAL AVE 128"), "unit_ne")])

    # ---- round 2 (C6 re-run, 2026-11-29): C6-1, C6-6..C6-10, conventions 3, 5, 13-15, identity item 3 / P4 / P5 / P6 ----
    @check("R1  P4: a computed TWO_UNITS relation stays a distinction when both records match a third")
    def _():
        a = mk(1, 2021, trk="B21-1", addr="10 OAK ST", bp=("2021-05-01", 1))
        c = mk(2, 2022, trk="B21-2", addr="10 OAK ST", bp=("2021-05-01", 1))
        k = mk(3, 2023, trk="", addr="10 OAK ST", bp=("2021-05-01", 1))
        R = run([a, c, k])
        return all_ok([expect("a/c two units", R.rel[(1, 2)].verdict, "TWO_UNITS"), expect("a/k same", R.rel[(1, 3)].verdict, "SAME"),
                       expect("c/k same", R.rel[(2, 3)].verdict, "SAME"), expect("a and c in different clusters", R.cluster[1] != R.cluster[2], True)])

    @check("R2  item 2: permit ids compare like with like (separators removed vs zeros stripped); `COMR-202-0257` differs from `COMR-2020-0257`")
    def _():
        return all_ok([expect("cross-form", permit_rel("COMR-202-0257", "COMR-2020-0257"), "differs"),
                       expect("zero strip", permit_rel("COMR-2020-0257", "COMR-2020-257"), "equal"),
                       expect("year form", permit_rel("BP-2024-00110", "bp2024 110"), "equal"),
                       expect("separators", permit_rel("BCB1820580", "BCB 1820580"), "equal")])

    @check("R3  convention 5: placeholder phrases make the address missing whatever number precedes them")
    def _():
        ar = ref.address_relation
        phr = ("9999 TO BE ASSIGNED, TO BE ASSIGNED 99999", "00000 NO ADDRESS", "0 UNKNOWN", "123 TBD", "5 NOT ASSIGNED", "7 NONE ASSIGNED", "3 NO ASSIGNED")
        return all_ok([expect(x, ar(x, "179 VAN ESS WAY"), "m") for x in phr] + [expect("real 9999 address stays", ref.parse_address("9999 SWORDFISH CIR") is not None, True)])

    @check("R4  convention 12: a street name with only a zip/city tail and no house number is missing (`IVY LN, FONTANA, CA 92335`)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Ivy/Banana", ar("IVY LN, FONTANA, CA 92335", "BANANA AVE, FONTANA, CA 92335"), "m"),
                       expect("Bains", ar("BAINS CT, CASTRO VALLEY, CA 94546", "18529 BAINS CT, CASTRO VALLEY, CA 94546"), "m")])

    @check("R5  item 5: `BLDG# F` vs `BLDG# A` are different designators (unit_ne)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("F/A", ar("891 CEMO CIR BLDG# F", "891 CEMO CIR BLDG# A"), "unit_ne"), expect("F/F", ar("891 CEMO CIR BLDG# F", "891 CEMO CIR BLDG #F"), "eq"),
                       expect("vs none", ar("891 CEMO CIR BLDG# F", "891 CEMO CIR"), "umiss"), expect("#Lot still LOT", ar("5 OAK ST #Lot 80", "5 OAK ST Lot 80"), "eq")])

    @check("R6  P5/C6-3: identical rows with no permit and no house-number address (unit text, intersection) are one unit per row, flagged")
    def _():
        out = []
        for addr, trk in (("POPPET AVE, UNIT 2", ""), ("Blue Jay Way and Lynx Ln", "19952")):
            same = dict(trk=trk, addr=addr, bp=("2021-05-01", 1))
            rows = [mk(1, 2021, **same), mk(2, 2021, **same)]
            if trk:
                rows += [mk(3, 2021, trk=trk, addr="10 OAK ST", bp=("2021-06-01", 1)), mk(4, 2021, trk=trk, addr="20 ELM ST", bp=("2021-07-01", 1))]
            R = run(rows)
            out.append(expect(addr, {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "flagged:unlabeled_identical_row", 2: "flagged:unlabeled_identical_row"}))
        return all_ok(out)

    @check("R7  P6 rules 7/8: one unit counts once across a mixed SAME/NEAR group (family 14), and a partner blanked by rule 5 is outside the near group (family 20)")
    def _():
        ent = ("2021-08-31", 1)
        rows = [mk(1, 2022, addr="1015 ELM AVE", ent=ent), mk(2, 2023, addr="1015 ELM AVE, UNIT A", ent=ent),
                mk(3, 2024, addr="1015 ELM AVE, UNIT A", ent=ent), mk(4, 2025, addr="1015 ELM AVE, UNIT A", ent=ent)]
        R = run(rows)
        fam14 = [expect("units", units(R), {(2021, E): 1}), expect("cells", cell_outs(R),
                 {(1, E): "relocated:2021", (2, E): "blanked", (3, E): "blanked", (4, E): "blanked"})]
        u1 = mk(1, 2019, addr="5 OAK ST", ent=("2018-05-05", 1))
        u2 = mk(2, 2020, addr="5 OAK ST", ent=("2018-09-09", 1))
        n = mk(3, 2021, addr="5 OAK ST UNIT A", ent=("2018-09-09", 1))
        R2 = run([u1, u2, n])
        return all_ok(fam14 + [expect("fam20 N relocates", cell_outs(R2)[(3, E)], "relocated:2018"), expect("fam20 U2 blanked by rule 5", cell_outs(R2)[(2, E)], "blanked")])

    @check("R8b C6-1: a digit-free PROJECT_NAME or STREET_ADDRESS is not a missing copy field (the no-digit predicate is for identifiers)")
    def _():
        out = []
        for col, key, a_val, b_val in (("PROJECT_NAME", "proj", "Lane ADU", "OAK GROVE"), ("STREET_ADDRESS", "addr", "MAIN ST", "OAK AVE")):
            kw = dict(trk="B21-9400", addr="95 CEDAR ST", proj="PROJ A", bp=("2021-05-01", 1))
            R = run([mk(1, 2021, **dict(kw, **{key: a_val})), mk(2, 2021, **dict(kw, **{key: b_val}))])
            out.append(expect(col + " two digit-free values are no copy", R.typos, []))
        kw = dict(trk="B21-9401", addr="96 CEDAR ST", bp=("2021-05-01", 1))
        R = run([mk(1, 2021, proj="Lane ADU", **kw), mk(2, 2021, proj="", **kw)])
        return all_ok(out + [expect("blank beside a digit-free real name still copies", row_outs(R), {1: "kept", 2: "deduplicated"})])

    @check("R8  C6-1: a column missing under item 1 (`N/A` APN, `N/A` PROJECT_NAME) makes the row a copy")
    def _():
        out = []
        for col, key, intact in (("APN", "apn", "53820510002"), ("PROJECT_NAME", "proj", "PROJ 5")):
            kw = dict(trk="B21-9300", addr="93 CEDAR ST", apn="53820510002", proj="PROJ 5", bp=("2021-05-01", 1))
            R = run([mk(1, 2021, **kw), mk(2, 2021, **dict(kw, **{key: "N/A"}))])
            out += [expect(col + " rows", row_outs(R), {1: "kept", 2: "deduplicated"}), expect(col + " typos", [(x["src"], x["column"]) for x in R.typos], [(2, col)])]
        return all_ok(out + [expect("N/A APN reads missing (item 1), not damaged", ref._apn_state("N/A")[0], "missing"),
                             expect("N/A APN vs real APN: parcel missing", ref.parcel_relation("N/A", "", "53820510002", ""), "missing")])

    @check("R9  C6-6: P6 same-unit rules never act between a project row (count above 1) and a count-1 row (Dixon 817901 vs 83601)")
    def _():
        proj = mk(1, 2022, trk="PA 21-29", addr="", cat="5+", ent=("2022-01-12", 180))
        unit = mk(2, 2023, trk="2021-0029", addr="1535 STONECROP LANE", ent=("2020-01-14", 1))
        R = run([proj, unit])
        return all_ok([expect("relation is NEAR or SAME", R.rel[(1, 2)].verdict in ("NEAR", "SAME"), True), expect("unit cell kept as its own", cell_outs(R)[(2, E)], "relocated:2020")])

    @check("R10 C6-7: a blank or missing-token PROJECT_NAME (`N/A`, `NONE`) never links R7 cells; a real name, digit-free or not, does")
    def _():
        out = []
        for name, linked in (("N/A", False), ("NONE", False), ("n/a.", False), ("Lane ADU", True), ("OAK GROVE", True), ("ALPHA 1", True)):
            p = mk(1, 2021, addr="1 A ST", proj=name, bp=("2021-05-01", 3))
            u = mk(3, 2022, addr="7 B ST", proj=name, bp=("2021-05-01", 1))
            R = run([p, u], p7="on")
            out.append(expect(name, units(R), {(2021, P): 3} if linked else {(2021, P): 4}))
        return all_ok(out)

    @check("R11 C6-8: a permit id in PROJECT_NAME on two addresses is a project number (removed from the comparison like a tracking id)")
    def _():
        rows = [mk(1, 2021, proj="PRJ2020-000294", addr="11718 S NEW HAMPSHIRE AVE", bp=("2021-05-01", 1)),
                mk(2, 2021, proj="PRJ2020-000294", addr="11716 S NEW HAMPSHIRE AVE", bp=("2021-05-01", 1)),
                mk(3, 2022, proj="PRJ2020-000294", addr="", bp=("2021-05-01", 1))]
        ctx = ref.build_context(rows)
        return all_ok([expect("project-name id removed", ref.effective_tokens(rows[2], ctx)[1], [])])

    @check("R12 C6-9: D1t and R-2 do not merge rows that R3 counts one unit per row (no permit, no house-number address); a case-file entry still does")
    def _():
        a = mk(1, 2021, addr="CURTIS LN, UNIT 2", bp=("2021-11-12", 1))
        b = mk(2, 2021, addr="CURTIS LN, UNIT 2", bp=("2021-11-17", 1))
        a2 = mk(1, 2021, addr="12 CURTIS LN", bp=("2021-11-12", 1))
        b2 = mk(2, 2021, addr="12 CURTIS LN", bp=("2021-11-17", 1))
        r1 = mk(1, 2022, addr="N/A", apn="957800010", bp=("2022-05-09", 1))
        r2 = mk(2, 2022, addr="N/A", apn="957800010", bp=("2022-12-15", 1))
        return all_ok([expect("no unit-naming id", units(run([a, b])), {(2021, P): 2}), expect("control: house-number address merges", units(run([a2, b2])), {(2021, P): 1}),
                       expect("entry still merges", units(run([r1, r2], [entry(r1, r2, P, "one_unit")])), {(2022, P): 1})])

    @check("R13 C6-10: PRIOR_APN is a parcel value; equal when any value of one record matches any value of the other")
    def _():
        pr = ref.parcel_relation
        return all_ok([expect("both priors equal, APNs disjoint", pr("111111111", "999999999", "222222222", "999999999"), "equal"),
                       expect("apn equals other's prior", pr("111111111", "", "222222222", "111111111"), "equal"),
                       expect("nothing equal", pr("111111111", "333333333", "222222222", "444444444"), "differs"),
                       expect("missing prior does not equal", pr("111111111", "", "222222222", ""), "differs")])

    @check("R14 convention 13: directionals are part of the street name (position-free); different ones differ; one-sided reads pre")
    def _():
        ar = ref.address_relation
        return all_ok([expect("pre/post", ar("3624 N GRIFFIN AVE", "3624 GRIFFIN AVE N"), "eq"), expect("different", ar("126 E GRAND VIEW", "126 W GRAND VIEW"), "ne"),
                       expect("LA VERNE", ar("617 W LA VERNE ST", "617 S LA VERNE ST"), "ne"), expect("one side", ar("126 E GRAND VIEW AVE", "126 GRAND VIEW AVE"), "pre"),
                       expect("spelled out", ar("126 EAST GRAND VIEW AVE", "126 E GRAND VIEW AVE"), "eq")])

    @check("R14 R7: convention 13: parcel + same street links when directionals are equal or one side has none, not when they differ")
    def _():
        out = []
        for udir, linked in (("S", False), ("N", True), ("", True)):
            p = mk(1, 2021, addr="100 N MAIN ST", apn="111-111-111", bp=("2021-05-01", 3))
            u = mk(2, 2022, addr=("200 %s MAIN ST" % udir).replace("  ", " "), apn="111-111-111", bp=("2021-05-01", 1))
            out.append(expect("U on `%s MAIN`" % udir, units(run([p, u], p7="on")), {(2021, P): 3} if linked else {(2021, P): 4}))
        return all_ok(out)

    @check("R15 convention 14: apostrophes and periods inside a name drop; spacing around & is normalized")
    def _():
        ar = ref.address_relation
        return all_ok([expect("O'Melveny", ar("624 O'Melveny Avenue", "624 OMELVENY AVE"), "eq"), expect("Hunter's", ar("10 Hunter's Hill Rd", "10 Hunters Hill Rd"), "eq"),
                       expect("A & B", ar("520 FLORENCE AVE A & B", "520 FLORENCE AVE A&B"), "eq"), expect("A&B vs none", ar("520 FLORENCE AVE A & B", "520 FLORENCE AVE"), "umiss")])

    @check("R16 convention 15: a parenthesized designator is a designator; other parenthesized text drops")
    def _():
        ar = ref.address_relation
        return all_ok([expect("(LOT 11) = LOT 11", ar("123 MAIN ST (LOT 11)", "123 MAIN ST LOT 11"), "eq"),
                       expect("(LOT 11) vs (LOT 12)", ar("123 MAIN ST (LOT 11)", "123 MAIN ST (LOT 12)"), "unit_ne"),
                       expect("numberless street, same lot", ar("THOMAS TERRACE (LOT #4)", "THOMAS TERRACE (LOT #4)"), "eq"),
                       expect("numberless street, other lot", ar("THOMAS TERRACE (LOT #4)", "THOMAS TERRACE (LOT #6)"), "ne"),
                       expect("other parens drop", ar("123 MAIN ST (Detached ADU)", "123 MAIN ST"), "eq")])

    # ---- round 3 (C6-11..C6-18, conventions 16-19, re-run 2 findings) -------------------------------------------------
    def verdict(a, b, ctx=None):
        return ref.relate(a, b, ctx or ref.Ctx()).verdict

    def pair(juris, a_trk, b_trk, addr="1109 EVELYN AVE", ya=2021, yb=2021, ent=("2020-11-09", 1), **kw):
        kwb = dict(kw)
        kwb.update({k[2:]: v for k, v in list(kw.items()) if k.startswith("b_")})
        kwa = {k: v for k, v in kw.items() if not k.startswith("b_")}
        kwb = {k: v for k, v in kwb.items() if not k.startswith("b_")}
        return (mk(1, ya, trk=a_trk, addr=addr, ent=ent, juris=juris, **kwa), mk(2, yb, trk=b_trk, addr=addr, ent=ent, juris=juris, **kwb))

    @check("S1  C6-11 (a): planning against building ids of one house are one unit (Albany, Bradbury); limits and controls stay two")
    def _():
        a, b = pair("ALBANY", "20-056", "20210215 A", ya=2021, yb=2022)
        c, d = pair("BRADBURY", "AR 15-010", "BPC 4134", addr="11 DEODAR LN", ya=2021, yb=2022)
        pa, pb = pair("ALBANY", "20-056", "20-057", ya=2021, yb=2022)
        bb1, bb2 = pair("BIG BEAR LAKE", "21-00247", "24-00011", addr="896 GREAT SPIRITS WAY", ya=2021, yb=2022)
        e, f = pair("ALBANY", "20-056", "20210215 A", ya=2021, yb=2022)
        f["STREET_ADDRESS"] = "1111 EVELYN AVE"
        g, h = pair("ALBANY", "20-056", "20210215 A", ya=2021, yb=2022)
        h["BP_ISSUE_DT1"], h["NO_BUILDING_PERMITS"], h["ENT_APPROVE_DT1"], h["NO_ENTITLEMENTS"] = "2020-12-01", "1", "", "0"
        i, j = pair("ALBANY", "20-056", "20210215 A", ya=2021, yb=2022)
        j["UNIT_CAT"] = "ADU"
        k, l = pair("ALBANY", "20-056", "20210215 A", ya=2021, yb=2022, ent=("2020-11-09", 2))
        return all_ok([expect("Albany", verdict(a, b), "SAME"), expect("Bradbury", verdict(c, d), "SAME"),
                       expect("planning against planning stays two", verdict(pa, pb), "TWO_UNITS"),
                       expect("Big Bear building against building stays two", verdict(bb1, bb2), "TWO_UNITS"),
                       expect("different house number", verdict(e, f), "UNRELATED"),
                       expect("no shared stage event", verdict(g, h), "TWO_UNITS"), expect("different UNIT_CAT", verdict(i, j), "TWO_UNITS"),
                       expect("count above 1 is no shared count-1 event", verdict(k, l), "TWO_UNITS")])

    @check("S2  C6-11 (b): the same permit number twice in one filing is one unit; limits (address id, parcel-shaped id, scope, attached) stay two")
    def _():
        kw = dict(apn="008-027-24", b_apn="008-027-25")
        a, b = pair("LAKE COUNTY", "BLD22-00022", "BLD22-00022", addr="4975 SODA BAY RD", **kw)
        ctrl = pair("LAKE COUNTY", "BLD22-00022", "BLD22-00023", addr="4975 SODA BAY RD", **kw)
        addr_id = pair("DAVIS", "1651 HARVEST", "1651 HARVEST", addr="1651 HARVEST", **kw)
        parcel_id = pair("MAYWOOD", "6313-022-001", "6313-022-001", addr="4303 E 52ND ST", **kw)
        jadu = pair("AZUSA", "ADU-2022-66", "ADU-2022-66", addr="544 E 4TH ST", proj="JADU", b_proj="ADU", **kw)
        sqft = pair("MAYWOOD", "B20-000-123", "B20-000-123", addr="4303 E 52ND ST", proj="NEW 682 SF ADU", b_proj="ADDITION 400 SF", **kw)
        attached = pair("LIVERMORE", "D190687", "D190687", addr="673 SANDALWOOD DR", cat="SFA", **kw)
        sfd = pair("LIVERMORE", "D190687", "D190687", addr="673 SANDALWOOD DR", cat="SFD", **kw)
        notes_differ = pair("LAKE COUNTY", "BLD22-00022", "BLD22-00022", addr="4975 SODA BAY RD", notes="ADU front", b_notes="ADU rear", **kw)
        other_filing = pair("LAKE COUNTY", "BLD22-00022", "BLD22-00022", addr="4975 SODA BAY RD", yb=2022, **kw)
        return all_ok([expect("Lake County", verdict(a, b), "SAME"), expect("different permit, same filing stays two", verdict(*ctrl), "TWO_UNITS"),
                       expect("id is the street address", verdict(*addr_id), "TWO_UNITS"), expect("id has parcel shape", verdict(*parcel_id), "TWO_UNITS"),
                       expect("JADU against ADU", verdict(*jadu), "TWO_UNITS"), expect("different square footage", verdict(*sqft), "TWO_UNITS"),
                       expect("attached housing on different parcels", verdict(*attached), "TWO_UNITS"),
                       expect("detached on different parcels is one", verdict(*sfd), "SAME"),
                       expect("J2: differing NOTES stay separate", verdict(*notes_differ), "TWO_UNITS"),
                       expect("other filing, equal permit, parcels differ: not two", verdict(*other_filing) != "TWO_UNITS", True)])

    @check("S3  C6-12: a unit named in NOTES is the record's designator when its address has none and the other record has one")
    def _():
        rr = ref.record_address_relation
        m = lambda addr, notes: mk(1, 2022, addr=addr, notes=notes)
        return all_ok([expect("B101 vs B102", rr(m("968 MISSION DR", "B101"), m("968 MISSION DR", "B102")), "unit_ne"),
                       expect("B101 vs address Unit B101", rr(m("968 MISSION DR", "B101"), m("968 MISSION DR, Unit B101", "")), "eq"),
                       expect("Unit 101 vs Unit 111", rr(m("100 CYPRESS ST", "Unit 101"), m("100 CYPRESS ST", "Unit 111")), "unit_ne"),
                       expect("BLDG 8 vs Bldg 8 in the address", rr(m("5 OAK ST", "BLDG 8"), m("5 OAK ST BLDG 8", "")), "eq"),
                       expect("Unit 130 vs Unit 130 of 135", rr(m("5 OAK ST", "Unit 130"), m("5 OAK ST", "Unit 130 of 135")), "eq"),
                       expect("one-sided note does not split", rr(m("5 OAK ST", "Unit 130"), m("5 OAK ST", "")), "eq"),
                       expect("#5 note", rr(m("5 OAK ST", "#5"), m("5 OAK ST", "#6")), "unit_ne"),
                       expect("free text is no designator", rr(m("5 OAK ST", "NEW ADU"), m("5 OAK ST", "ADU REAR")), "eq")])

    @check("S4  C6-13: a letters-only code inside a hyphenated id is part of the permit; a record-type label where ids differing only in it share an address")
    def _():
        sd = [mk(1, 2021, trk="PDS2020-RESPRI-000289", addr="3183 VIA MONTEVINA"), mk(2, 2021, trk="PDS2020-RESACC-000289", addr="30810 HILLTOP VIEW CT"),
              mk(3, 2021, trk="PDS2020-TPHSPM-000289", addr="2230 PUNTA ROCA RD")]
        ctx = ref.build_context(sd)
        fr = [mk(1, 2021, trk="FR2021-SDBP-0012", addr="5 OAK ST"), mk(2, 2022, trk="FR2021-MSFN-0012", addr="5 OAK ST")]
        fr2 = [mk(1, 2021, trk="FR2021-SDBP-0012", addr="5 OAK ST"), mk(2, 2022, trk="FR2021-MSFN-0012", addr="9 ELM ST")]
        return all_ok([expect("codes distinguish permits", ref.permit_relation(sd[0], sd[1], ctx), "differs"),
                       expect("distinct ids are no project number", [len(ref.effective_tokens(r, ctx)[0]) for r in sd], [1, 1, 1]),
                       expect("Fresno label drops", ref.permit_relation(fr[0], fr[1], ref.build_context(fr)), "equal"),
                       expect("no shared address: code stays", ref.permit_relation(fr2[0], fr2[1], ref.build_context(fr2)), "differs")])

    @check("S5  C6-14: a word with letters and digits in PROJECT_NAME is a permit id; a digits-only word is not")
    def _():
        pt = lambda s: [t["text"] for t in ref.project_tokens(s)]
        return all_ok([expect("parenthesized id", pt("The Courtyards - Bldg A (PEN19-0110)"), ["PEN19-0110"]),
                       expect("digits only", pt("Phase 1-4 and 3-8"), []), expect("two ids", pt("B24-0712 ADU22-00019"), ["B24-0712", "ADU22-00019"]),
                       expect("plain words", pt("OAK GROVE"), [])])

    @check("S6  C6-15: a record SAME with two records that are two projects belongs to one of them; the stage event, designator and parcel decide before the earliest filing")
    def _():
        # Hollister: k (no address) is SAME with p1 and p2, which are UNRELATED; the stage event names p1 (a later filing than p2)
        k = mk(1, 2018, trk="2016-3", addr="", ent=("2017-01-26", 48))
        p1 = mk(2, 2025, trk="TM 2016-3", addr="961 TRINITY DR", ent=("2017-01-26", 48))
        p2 = mk(3, 2022, trk="CUP 2016-3", addr="SOUTH ST & WESTSIDE BLVD", ent=("2022-02-01", 5))
        R = run([k, p1, p2])
        # designator: k's NOTES `Unit A` names p1 (`Unit A`); p2 is an earlier filing with different dates
        k2 = mk(1, 2023, addr="12770 TORCH ST", notes="Unit A", ent=("2020-01-01", 1))
        q1 = mk(2, 2025, trk="B21-1", addr="12770 TORCH ST UNIT A", ent=("2021-01-01", 1))
        q2 = mk(3, 2022, trk="B21-2", addr="12770 TORCH ST", ent=("2022-01-01", 1))
        R2 = run([k2, q1, q2])
        # parcel: k's APN equals p1's; p2 has none; no other key separates; p2 is the earlier filing
        k3 = mk(1, 2023, addr="500 PINE ST", apn="111-222-333", ent=("2020-01-01", 1))
        r1 = mk(2, 2025, trk="B21-1", addr="500 PINE ST", apn="111-222-333", ent=("2021-01-01", 1))
        r2 = mk(3, 2022, trk="B21-2", addr="500 PINE ST", ent=("2022-01-01", 1))
        R3 = run([k3, r1, r2])
        return all_ok([expect("stage event (Hollister)", R.cluster[1] == R.cluster[2] and R.cluster[1] != R.cluster[3], True),
                       expect("designator", R2.rel[(1, 2)].verdict == R2.rel[(1, 3)].verdict == "SAME" and R2.cluster[1] == R2.cluster[2] != R2.cluster[3], True),
                       expect("parcel", R3.rel[(1, 2)].verdict == R3.rel[(1, 3)].verdict == "SAME" and R3.cluster[1] == R3.cluster[2] != R3.cluster[3], True)])

    @check("S7  C6-16: different valid APNs at an intersection address are evidence of two")
    def _():
        a = mk(1, 2021, addr="SEC Limonite Ave and Scholar Way", apn="111-222-333")
        b = mk(2, 2022, addr="Limonite Ave and Scholar Way", apn="111-222-444")
        c = mk(3, 2022, addr="Limonite Ave and Scholar Way", apn="111-222-333")
        d = mk(4, 2022, addr="Limonite Ave and Scholar Way", apn="")
        return all_ok([expect("different APNs", verdict(a, b), "TWO_UNITS"), expect("same APN", verdict(a, c), "SAME"), expect("APN missing", verdict(a, d), "SAME")])

    @check("S7b  C6-16: an address with a house number is no intersection (Sacramento `1520 X` is house 1520 on street X; different APNs are not evidence)")
    def _():
        a = mk(1, 2022, trk="COM-2013118", addr="1520 X ,SACRAMENTO,CA", apn="009-0261-013-0000", juris="SACRAMENTO")
        b = mk(2, 2021, trk="COM-2013118", addr="1520 X ,SACRAMENTO,CA", apn="903000000000", juris="SACRAMENTO")
        return all_ok([expect("not two units", verdict(a, b) != "TWO_UNITS", True)])

    @check("S8  C6-17: a cell keeps every flag the rules give it (date_interpreted and several_in_year_owners)")
    def _():
        rows = [mk(1, 2021, addr="5 OAK ST", ent=("2021-03-01", 1)), mk(2, 2022, addr="5 OAK ST", ent=("2122-04-01", 1))]
        corr = [{"JURIS_NAME": "TESTVILLE", "CNTY_NAME": "Test", "YEAR": "2022", "APN": "", "STREET_ADDRESS": "5 OAK ST", "JURS_TRACKING_ID": "",
                 "PROJECT_NAME": "", "UNIT_CAT": "SFD", "TENURE": "Owner", "stage": "entitlement", "date_as_entered": "2122-04-01",
                 "interpreted_date": "2022-04-01", "reason": "test"}]
        R = ref.run(rows, ref.Disambiguation(), corr, "off")
        return expect("flags", cell_outs(R)[(2, E)], "flagged:date_interpreted+several_in_year_owners")

    @check("S9  C6-18: conflicting counts keep the in-year owner's count (the other count is blank; its entered value is logged engine-side)")
    def _():
        R = run([mk(1, 2019, addr="258 UNION AVE", ent=("2019-05-01", 3)), mk(2, 2022, addr="258 UNION AVE", ent=("2019-05-01", 4))])
        return all_ok([expect("cells", cell_outs(R), {(1, E): "kept", (2, E): "blanked"}), expect("units", units(R), {(2019, E): 3})])

    @check("S10 convention 16: the last suffix word is the suffix; different suffixes are different streets, `pre` with equal parcel and permit; a doubled suffix reads once")
    def _():
        ar = ref.address_relation
        a = mk(1, 2021, trk="B21-1", addr="1038 REGAL CANYON DRIVE", apn="111-222-333")
        b = mk(2, 2022, trk="B21-1", addr="1038 REGAL CANYON ROAD", apn="111-222-333")
        c = mk(3, 2022, trk="B21-2", addr="1038 REGAL CANYON ROAD", apn="111-222-444")
        return all_ok([expect("core keeps CANYON", ref.parse_address("1038 Regal Canyon Dr")["core"], ("REGAL", "CANYON")),
                       expect("different suffixes", ar("1038 REGAL CANYON DRIVE", "1038 REGAL CANYON ROAD"), "ne"),
                       expect("pre with equal parcel and permit", ref.relate(a, b, ref.Ctx()).components["address"], "pre"),
                       expect("ne otherwise", ref.relate(a, c, ref.Ctx()).components["address"], "ne"),
                       expect("doubled suffix", ar("729 HERSHEY AVE AVE A", "729 HERSHEY AVE A"), "eq")])

    @check("S11 convention 17: an all-zero house number is a placeholder (missing)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("vacant lot", ar("0 - Vacant E Avenue S, Littlerock CA 93543", "0 - Vacant E Avenue S, Littlerock CA 93543"), "m"),
                       expect("0 house number", ar("0 MAIN ST", "0 MAIN ST"), "m"), expect("10 is a number", ar("10 MAIN ST", "10 MAIN ST"), "eq")])

    @check("S12 convention 18: a trailing unit number before a locality tail is a designator; a comma segment of 1 to 3 digits is one")
    def _():
        ar = ref.address_relation
        return all_ok([expect("600 vs 700", ar("185 Saxony Rd 600 Encinitas CA", "185 Saxony Rd 700 Encinitas CA"), "unit_ne"),
                       expect("600 vs none", ar("185 Saxony Rd 600 Encinitas CA 92024", "185 Saxony Rd"), "umiss"),
                       expect("city tail alone", ar("185 Saxony Rd Encinitas CA", "185 Saxony Rd"), "eq"),
                       expect("comma segment", ar("123 MAIN ST, 91, LA", "123 MAIN ST, 92, LA"), "unit_ne")])

    @check("S13 convention 19: a newline always splits an id field; a space only between two id-like words")
    def _():
        pt = lambda s: [t["text"] for t in ref.permit_tokens(s)]
        return all_ok([expect("newline between ids", pt("ABC2021-1234\nABC2021-1234"), ["ABC2021-1234", "ABC2021-1234"]),
                       expect("space between ids", pt("AB1234 CD5678"), ["AB1234", "CD5678"]),
                       expect("lot id stays whole", pt("TR 28943 L15-"), ["TR 28943 L15-"]),
                       expect("short words stay whole", pt("ABC123 DEF456"), ["ABC123 DEF456"]),
                       expect("a newline always splits", pt("ABC12\nDEF34"), ["ABC12", "DEF34"]),
                       expect("Glendale same id twice is one permit", permit_rel("B22-0001\nB22-0001", "B22-0001"), "equal")])

    @check("S14 re-run 2: numeric-form collisions are one token in the project-number census; with J3 narrowed, `RPPL2023004109` and `PRJ2023-004109` are two series")
    def _():
        la = [mk(1, 2021, trk="RPPL2023004109", addr="1 A ST"), mk(2, 2021, proj="PRJ2023-004109", addr="2 B ST"), mk(3, 2021, trk="RPPL2019004859", addr="3 C ST")]
        pa = [mk(1, 2021, trk="BP25-00059", addr="5369 HARRISON RD"), mk(2, 2021, trk="BP-SFR-25-0059", addr="6274 FOREST LN"), mk(3, 2021, trk="B21-77", addr="1 X ST")]
        cl, cp = ref.build_context(la), ref.build_context(pa)
        return all_ok([expect("RPPL/PRJ are different series: no project number", [len(ref.effective_tokens(la[0], cl)[0]), len(ref.effective_tokens(la[1], cl)[1])], [1, 1]),
                       expect("unrelated id stays", len(ref.effective_tokens(la[2], cl)[0]), 1),
                       expect("BP25-00059 / BP-SFR-25-0059 (prefix contained)", [len(ref.effective_tokens(pa[0], cp)[0]), len(ref.effective_tokens(pa[1], cp)[0])], [0, 0]),
                       expect("other id stays", len(ref.effective_tokens(pa[2], cp)[0]), 1)])

    @check("S15 re-run 2: same-filing rows whose counts differ while the dates agree are separate entries, each counted (Anaheim AVANTI)")
    def _():
        d = ("2019-12-03", 0)
        rows = [mk(1, 2021, addr="100 AVANTI BLVD", apn="111-222-333", notes="note one", ent=(d[0], 6)),
                mk(2, 2021, addr="100 AVANTI BLVD", apn="111-222-333", notes="note two", ent=(d[0], 12)),
                mk(3, 2021, addr="100 AVANTI BLVD", apn="111-222-333", notes="note three", ent=(d[0], 12))]
        R = run(rows)
        return all_ok([expect("units", units(R), {(2019, E): 30}),
                       expect("every cell counted", sorted(set(cell_outs(R).values())), ["relocated:2019"]),
                       expect("rows flagged", [("same_filing_count_differs" in R.row_out[s]["flags"]) for s in (1, 2, 3)], [True, True, True])])

    @check("S16 re-run 2: R7's parcel link tolerates the `...000` suffix and reads PRIOR_APN as a parcel value")
    def _():
        out = []
        for name, u_apn, u_prior, linked in (("...000 suffix", "71270048000", "", True), ("PRIOR_APN", "222222222", "071270048", True), ("different parcel", "999888777", "", False)):
            p = mk(1, 2022, addr="1224 OLD ALTURAS RD A", apn="071-270-048", bp=("2022-03-25", 4))
            u = mk(2, 2023, addr="1206 OLD ALTURAS RD", apn=u_apn, prior=u_prior, bp=("2022-03-25", 1))
            out.append(expect(name, units(run([p, u], p7="on")), {(2022, P): 4} if linked else {(2022, P): 5}))
        return all_ok(out)

    @check("S17 re-run 2: the directional of an address list is the street's own (convention 13)")
    def _():
        a = ref.parse_address("6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD")
        b = ref.parse_address("10010 S GRAPE ST BUILDING D; 10010 S GRAPE ST BUILDING E; 2062 E 99TH PL")
        return all_ok([expect("Topanga", (a["dir"], a["core"], a["nums"]), (("N",), ("TOPANGA", "CANYON"), ("6263",))), expect("Grape", b["dir"], ("S",)),
                       expect("same street link", ref._dir_compatible(b["dir"], ("S",)), True)])

    @check("S18 re-run 2: R-2's evidence of two is met when later filings show two records; triangle ownership keeps them apart (Beaudry)")
    def _():
        apn = "049A-1313-009-00"
        rows = [mk(1, 2022, addr="5517 BEAUDRY ST", apn=apn, ent=("2022-09-09", 1)), mk(2, 2022, addr="5517 BEAUDRY ST", apn=apn, ent=("2022-10-12", 1)),
                mk(3, 2023, trk="ZC22-012", addr="5517 BEAUDRY ST", apn=apn, ent=("2022-09-09", 1)),
                mk(4, 2023, trk="ZC22-013", addr="5517 BEAUDRY ST", apn=apn, ent=("2022-10-12", 1))]
        R = run(rows)
        return all_ok([expect("units", units(R), {(2022, E): 2}), expect("2022 rows both kept", {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "kept", 2: "kept"})])

    @check("S19 P6 rule 7: only the earliest filing's first cell (ties: first in file order) relocates; the rest, later copies in that filing too, are blanked")
    def _():
        d = ("2019-04-01", 1)
        rows = [mk(1, 2021, addr="30 PINE ST", apn="111-222-333", ent=d), mk(2, 2020, addr="30 PINE ST", apn="111-222-333", notes="first", ent=d),
                mk(3, 2020, addr="30 PINE ST", apn="111-222-333", notes="second", ent=d)]
        R = run(rows)
        return all_ok([expect("units", units(R), {(2019, E): 1}),
                       expect("cells", cell_outs(R), {(2, E): "relocated:2019", (3, E): "blanked", (1, E): "blanked"})])

    @check("S20 C6-15 group membership: Hemet 1346 Division Ct shape counts 2 residences (one SFR, one ADU) in every file order")
    def _():
        import random
        kw = dict(addr="1346 DIVISION CT", proj="B2203-148", apn="464-340-019")
        recs = [(y, dict(trk="SFR", cat="SFD", bp=("2022-05-05", 1), co=("2022-05-11", 1), **kw)) for y in (2022, 2023, 2024, 2025)]
        recs += [(y, dict(trk="ADU", cat="SFD" if y == 2022 else "ADU", bp=("2022-03-03", 1), co=("2022-09-14", 1), **kw)) for y in (2022, 2023, 2024, 2025)]
        recs.append((2022, dict(trk="SFR", cat="SFD", notes="second SFR entry", **kw)))
        rng = random.Random(5)
        orders = [list(range(9)), list(range(8, -1, -1))] + [rng.sample(range(9), 9) for _ in range(60)]
        seen = set()
        for order in orders:
            rows = [mk(i + 1, recs[j][0], ent=("2021-07-08", 1), **recs[j][1]) for i, j in enumerate(order)]
            u = units(ref.run(rows, ref.Disambiguation(), (), "off"))
            seen.add((u.get((2021, E)), u.get((2022, P)), u.get((2022, C))))
        return expect("(entitlements, permits, completions) over %d orders" % len(orders), seen, {(2, 2, 2)})

    @check("S21 C6-15: a SAME link ranks over a NEAR link before the earliest filing")
    def _():
        k = mk(1, 2023, addr="9 ELM ST", ent=("2020-01-01", 1))
        p1 = mk(2, 2025, trk="B21-1", addr="9 ELM ST", ent=("2021-01-01", 1))
        p2 = mk(3, 2022, trk="B21-2", addr="9 ELM ST", ten="Renter", ent=("2022-01-01", 1))
        R = run([k, p1, p2])
        return all_ok([expect("links", (R.rel[(1, 2)].verdict, R.rel[(1, 3)].verdict, R.rel[(2, 3)].verdict), ("SAME", "NEAR", "TWO_UNITS")),
                       expect("k joins p1, not p2", R.cluster[1] == R.cluster[2] and 3 not in R.near.get(1, set()), True)])

    @check("S22 C6-11 (b) for SAME pairs: equal permit-id sets, one house, one filing: the shared event counts once (Manteca Cerri); overlapping sets stay two (Oxnard 523 Devonshire)")
    def _():
        kw = dict(trk="B21-5555", addr="11 CERRI CT", apn="111-222-333")
        r1 = mk(1, 2021, bp=("2021-05-01", 1), **kw)
        r2 = mk(2, 2021, bp=("2021-05-01", 1), co=("2021-09-01", 1), **kw)
        R = run([r1, r2])
        ox = dict(addr="523 DEVONSHIRE DR", apn="111-222-333", bp=("2021-05-01", 1))
        R2 = run([mk(1, 2021, trk="23-131-44 | 23-1448", **ox), mk(2, 2021, trk="23-131-45 | 23-1448", **ox)])
        return all_ok([expect("Manteca units", units(R), {(2021, P): 1, (2021, C): 1}),
                       expect("Manteca cells", cell_outs(R), {(1, P): "kept", (2, P): "deduplicated", (2, C): "kept"}),
                       expect("Oxnard stays two", units(R2), {(2021, P): 2})])

    @check("S23 C6-14: a PROJECT_NAME id that is no project number is a usable permit for R3: identical rows are deduplicated (Lancaster)")
    def _():
        same = dict(trk="19952", proj="PRJ2024-000647", addr="0 - Vacant W Avenue A2, Lancaster CA 93536", bp=("2021-05-01", 1))
        rows = [mk(1, 2021, **same), mk(2, 2021, **same), mk(3, 2021, trk="19952", addr="10 OAK ST", bp=("2021-06-01", 1)),
                mk(4, 2021, trk="19952", addr="20 ELM ST", bp=("2021-07-01", 1))]
        return expect("rows", {k: v for k, v in row_outs(run(rows)).items() if k in (1, 2)}, {1: "kept", 2: "deduplicated"})

    @check("S24 identical rows: the survivor is the one whose coordinate pair recurs in another filing of the unit, else the first copy (Oso Ave)")
    def _():
        kw = dict(trk="24016-20000-06390", ent=("2024-03-01", 1), apn="111-222-333")
        a = mk(1, 2024, addr="7320-7322 N OSO AVE; 7320-7324 N OSO AVE", lat="34.05", lon="-118.24", **kw)
        b = mk(2, 2024, addr="7320-7322 N OSO AVE; 7320-7324 N OSO AVE", lat="34.24", lon="-118.57", **kw)
        c = mk(3, 2025, addr="7320-7322 N OSO AVE", lat="34.24", lon="-118.57", trk=kw["trk"], co=("2025-06-01", 1), apn="111-222-333")
        d = mk(4, 2025, addr="7320-7322 N OSO AVE", lat="34.99", lon="-118.99", trk=kw["trk"], co=("2025-06-01", 1), apn="111-222-333")
        R = run([a, b, c])
        R2 = run([a, b])
        return all_ok([expect("recurring point survives", {k: v for k, v in row_outs(R).items() if k in (1, 2)}, {1: "deduplicated", 2: "kept"}),
                       expect("no recurrence: first copy", {k: v for k, v in row_outs(R2).items()}, {1: "kept", 2: "deduplicated"})])

    @check("T1  C6-14: a PROJECT_NAME id needs letters and at least 3 digits; zoning codes `R-2`, `MU-2`, `R-13` are no ids (pair, census, R7)")
    def _():
        pt = lambda s: [t["text"] for t in ref.project_tokens(s)]
        rows = [mk(1, 2018, proj="ESCAYA R-2 PHASE 10", addr="930 CAMINO CANTERA", bp=("2018-04-12", 20)),
                mk(2, 2018, proj="MIXED USE ESCAYA MU-2", addr="1972 VIA BUENA", bp=("2018-04-12", 42)),
                mk(3, 2018, proj="OTHER R-2 PROJECT", addr="5 B ST", bp=("2018-04-12", 3))]
        R = run(rows, p7="on")
        return all_ok([expect("R-2", pt("LOT 5 R-2 PHASE"), []), expect("MU-2 and R-13", pt("MU-2 R-13"), []), expect("an id", pt("PEN19-0110 ADU22-00019"), ["PEN19-0110", "ADU22-00019"]),
                       expect("R7 does not link on a zoning code", units(R), {(2018, P): 65})])

    @check("T2  C6-11 (b): `ADU/JADU Permit` against `RES-ADU` is not a different scope")
    def _():
        a, b = pair("BIG BEAR LAKE", "24-00169", "24-00169", addr="690 COVE DR", proj="ADU/JADU Permit", b_proj="RES-ADU", ya=2025, yb=2025, apn="030602104", b_apn="306021040000", ent=("2025-01-02", 1))
        return expect("verdict", verdict(a, b), "SAME")

    @check("T3  convention 15: `(Second Unit)` drops; `(Unit B2)` is a designator")
    def _():
        ar = ref.address_relation
        return all_ok([expect("drops", ar("1021 W NORTH ST, B", "1021 W NORTH ST B (Second Unit)"), "eq"),
                       expect("drops with no unit letter", ar("1021 W NORTH ST", "1021 W NORTH ST (Second Unit)"), "eq"),
                       expect("designator", ar("1021 W NORTH ST (Unit B2)", "1021 W NORTH ST (Unit B3)"), "unit_ne")])

    @check("T4  convention 12 zip-only streets read m, with or without commas (`VINEYARD RD, CASTRO VALLEY, CA 94546`, `SERENITY LN FONTANA CA 92335`)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Vineyard", ar("VINEYARD RD, CASTRO VALLEY, CA 94546", "18564 VINEYARD RD, CASTRO VALLEY, CA 94546"), "m"),
                       expect("Mission/Ashland", ar("MISSION ST, HESPERIA, CA 92345", "ASHLAND RD, LUCERNE VALLEY, CA 92356"), "m"),
                       expect("no commas", ar("SERENITY LN FONTANA CA 92335", "SERENITY LN FONTANA CA 92335"), "m"),
                       expect("zip is not the street's digit", ref.parse_address("IVY LN, FONTANA, CA 92335"), None)])

    @check("T5  C6-11 (a): planning against building ids of one house count the shared event once (Glendale PADU/BCB, Laguna Beach CDP/R)")
    def _():
        g1 = mk(1, 2021, trk="PADU2101355", addr="628 W STOCKER ST A", cat="ADU", ent=("2021-04-16", 1), juris="GLENDALE")
        g2 = mk(2, 2021, trk="BCB2101372", addr="628 W STOCKER ST UNIT A", cat="ADU", ent=("2021-04-16", 1), bp=("2021-06-02", 1), juris="GLENDALE")
        R = run([g1, g2])
        l1 = mk(1, 2025, trk="R25-0379", addr="604 ANITA ST", cat="ADU", bp=("2025-03-03", 1), co=("2025-08-19", 1), juris="LAGUNA BEACH")
        l2 = mk(2, 2025, trk="CDP-2024-2589", addr="604 ANITA ST", cat="ADU", ent=("2025-01-09", 1), bp=("2025-03-03", 1), juris="LAGUNA BEACH")
        R2 = run([l1, l2])
        return all_ok([expect("Glendale units", units(R), {(2021, E): 1, (2021, P): 1}), expect("Glendale cells", cell_outs(R), {(1, E): "kept", (2, E): "deduplicated", (2, P): "kept"}),
                       expect("Laguna Beach units", units(R2), {(2025, E): 1, (2025, P): 1, (2025, C): 1})])

    @check("U1  C6-19: `unit_ne` links join no cells and are two projects for ownership (Baldwin Park 12770 Torch St shape: four units keep four permits, with the unit letter E read through convention 20)")
    def _():
        common = dict(cat="5+", ent=("2018-10-10", 1), bp=("2021-01-19", 1))
        rows = [mk(1, 2021, addr="12770 TORCH ST", apn="8550-005-024", **common),
                mk(2, 2022, addr="12770 TORCH ST D", apn="8550-021-056", co=("2022-12-13", 1), **common),
                mk(3, 2022, addr="12770TORCH ST E", apn="8550-021-055", co=("2022-12-13", 1), **common),
                mk(4, 2023, addr="12770TORCH ST C", apn="8550-021-057", co=("2023-02-14", 1), cat="5+", ent=("2019-06-29", 1), bp=("2021-01-19", 1)),
                mk(5, 2022, addr="12770 TORCH ST F", apn="8550-021-054", co=("2022-12-13", 1), **common)]
        R = run(rows)
        u = units(R)
        return all_ok([expect("permits", u.get((2021, P)), 4), expect("C keeps its 2019 entitlement", u.get((2019, E)), 1),
                       expect("C's permit is counted", cell_outs(R)[(4, P)] in ("relocated:2021", "kept"), True),
                       expect("no unit_ne link joins cells", all(R.rel[k].components["address"] != "unit_ne" or (k[0] not in R.near.get(k[1], ())) for k in R.rel), True)])

    @check("U2  C6-20: R7 does not merge project rows (655 West Spain St shape: rows of 5, 5 and 6 at one stage and date are all counted)")
    def _():
        rows = [mk(1, 2021, addr="655 W SPAIN ST", proj="SPAIN GROUP", bp=("2021-05-01", 5)), mk(2, 2022, addr="657 W SPAIN ST", proj="SPAIN GROUP", bp=("2021-05-01", 5)),
                mk(3, 2023, addr="659 W SPAIN ST", proj="SPAIN GROUP", bp=("2021-05-01", 6))]
        return expect("units", units(run(rows, p7="on")), {(2021, P): 16})

    @check("U3  P6 rules 5 and 8: a NEAR link alone does not join a J1 group (Glendale 22238/851735: both relocate)")
    def _():
        a = mk(1, 2022, trk="BCB1914239", addr="1520 GRANDVIEW AVE ADU", cat="ADU", apn="47287", ent=("2020-08-11", 1), bp=("2021-10-12", 1))
        b = mk(2, 2020, trk="BCB1914239", addr="1520 GRANDVIEW AVE ADU", cat="ADU", apn="5629-006-018", ent=("2019-07-18", 1), bp=("2019-07-18", 1))
        R = run([a, b])
        return all_ok([expect("relation", R.rel[(1, 2)].verdict, "NEAR"), expect("entitlements", {k: v for k, v in cell_outs(R).items() if k[1] == E}, {(1, E): "relocated:2020", (2, E): "relocated:2019"})])

    @check("U4  `AND` between house numbers is a number list (Solstice Place: the list holds 7392 and not 7378)")
    def _():
        lst = "7380, 7382, 7384, 7386, 7388, 7390 and 7392 Solstice Place"
        mix = "7380-7390 and 7392 Solstice Place"
        return all_ok([expect("list parse", ref.parse_address(lst)["nums"][-2:], ("7390", "7392")), expect("list holds 7392", ref._range_linked("7392 SOLSTICE PL", lst), True),
                       expect("list lacks 7378", ref._range_linked("7378 SOLSTICE PL", lst), False), expect("range plus number holds 7392", ref._range_linked("7392 SOLSTICE PL", mix), True),
                       expect("range plus number holds 7385", ref._range_linked("7385 SOLSTICE PL", mix), True)])

    @check("U5  convention 20: a lone N/S/E/W after the street suffix is a unit designator when other records at that house carry single-letter designators, else a directional")
    def _():
        mkr = lambda addr, y=2022: mk(1, y, addr=addr)
        e, d, c = mkr("12770 TORCH ST E"), mkr("12770 TORCH ST D"), mkr("12770 TORCH ST C")
        ctx = ref.build_context([e, d, c])
        e2, plain = mkr("5 OAK ST E"), mkr("5 OAK ST")
        ctx2 = ref.build_context([e2, plain])
        rr = ref.record_address_relation
        return all_ok([expect("E vs D with letter units around", rr(e, d, ctx), "unit_ne"), expect("E vs the building row", rr(e, mkr("12770 TORCH ST"), ctx), "umiss"),
                       expect("no census: a directional, no unit", rr(e, d), "umiss"), expect("no letter units at the house: directional, one-sided reads pre", rr(e2, plain, ctx2), "pre"),
                       expect("E and E equal", rr(e, mkr("12770 Torch St E", 2023), ctx), "eq")])

    @check("V1  C6-17: a row whose NOTES were concatenated under J2 is flagged `one_unit_concat_notes` at row level only, cross-filing and same-filing")
    def _():
        a = mk(1, 2021, addr="9 ELM ST", notes="x", bp=("2021-05-01", 1))
        b = mk(2, 2022, addr="9 ELM ST", notes="y", bp=("2021-05-01", 1))
        R = run([a, b], [entry(a, b, P, "one_unit_concat_notes")])
        c = mk(1, 2021, addr="9 ELM ST", notes="x", bp=("2021-05-01", 1))
        d = mk(2, 2021, addr="9 ELM ST", notes="y", bp=("2021-05-01", 1))
        R2 = run([c, d], [entry(c, d, P, "one_unit_concat_notes")])
        e = mk(1, 2021, addr="9 ELM ST", notes="x", bp=("2021-05-01", 1))
        f = mk(2, 2022, addr="9 ELM ST", notes="y", bp=("2021-05-01", 1))
        R3 = run([e, f], [entry(e, f, P, "one_unit")])
        return all_ok([expect("cross-filing cell carries no flag", cell_outs(R)[(1, P)], "kept"), expect("cross-filing row", row_outs(R)[1], "flagged:one_unit_concat_notes"),
                       expect("same-filing row", row_outs(R2)[1], "flagged:one_unit_concat_notes"), expect("plain one_unit is not flagged", cell_outs(R3)[(1, P)], "kept")])

    @check("V2  convention 21: an address list reads as its first address for the relation (Randi Ave list vs its first address), R7 range membership uses every number")
    def _():
        ar = ref.address_relation
        lst = "6300 N RANDI AVE BLDG F-1-77; 22121 W ERWIN ST BLDG 4"
        first = "6300 N RANDI AVE BLDG F-1-77"
        return all_ok([expect("list vs first", ar(lst, first), "eq"), expect("other street in the list ignored", ar(lst, "22121 W ERWIN ST BLDG 4"), "ne"),
                       expect("R7 list membership", ref._range_linked("7392 SOLSTICE PL", "7380, 7382 and 7384 Solstice Place; 7390 and 7392 Solstice Place"), True)])

    @check("V3  C6-11: a blank PROJECT_NAME on one side is not a different scope (Windrift Ct)")
    def _():
        a, b = pair("SAN DIEGO", "2021-4429", "2021-4429", addr="3038 WINDRIFT CT", proj="", b_proj="CAVANAGH-512 SF DETACHED ADU AND 405.75", apn="111-222-333", b_apn="111-222-334")
        return expect("verdict", verdict(a, b), "SAME")

    @check("V4  P6 rule 7: the same off-year value in two records of one filing counts once, first in file order (Anaheim A-TOWN shape); rows counted one per row are not collapsed")
    def _():
        kw = dict(trk="DEV2018-00027", apn="23212135", cat="SFA", ent=("2019-05-29", 14))
        a = mk(1, 2021, addr="A-TOWN: AREA G", proj="A-TOWN PHASE ONE", bp=("2021-09-01", 14), **kw)
        b = mk(2, 2021, addr="A-TOWN: AREA G", proj="A-TOWN PHASE TWO", bp=("2021-11-08", 14), **kw)
        R = run([a, b])
        u1 = dict(addr="POPPET AVE, UNIT 2", ent=("2019-05-01", 1))
        c = mk(3, 2021, **u1)
        d = mk(4, 2021, **u1)
        R2 = run([c, d])
        return all_ok([expect("entitlement counted once", {k: v for k, v in units(R).items() if k[1] == E}, {(2019, E): 14}),
                       expect("first copy relocates", (cell_outs(R)[(1, E)], cell_outs(R)[(2, E)]), ("relocated:2019", "blanked")),
                       expect("unlabeled identical rows counted per row", units(R2), {(2019, E): 2})])

    @check("V5  numbered avenues: `S AVENUE 20` is the street AVENUE 20 with directional S (`315 1/2-1/4 S AVENUE 20` vs `315 AVENUE 20` read `pre` on the street)")
    def _():
        ar = ref.address_relation
        p1, p2 = mk(1, 2020, addr="315 S AVENUE 20", apn="5447031008", bp=("2018-09-21", 1)), mk(2, 2018, addr="315 AVENUE 20", apn="5447031008", bp=("2018-09-21", 2))
        return all_ok([expect("S AVENUE 20 vs AVENUE 20", ar("315 S AVENUE 20", "315 AVENUE 20"), "pre"), expect("street core", ref.parse_address("233 E AVENUE 38")["core"], ("AVE", "38")),
                       expect("NORTH ST is still a street named North", ref.parse_address("12 S NORTH ST")["core"], ("@N",)),
                       expect("R7 same street name", units(run([p1, p2], p7="on")), {(2018, P): 2})])

    @check("W1  convention 22: on an MH record a trailing number of 1 to 3 digits is the space designator, suffix word or not (13162 I-8 BUSINESS 78 vs 20: unit_ne)")
    def _():
        rr = ref.record_address_relation
        m78, m20, m0 = (mk(1, 2021, addr="13162 I-8 BUSINESS 78", cat="MH"), mk(2, 2021, addr="13162 I-8 BUSINESS 20", cat="MH"), mk(3, 2021, addr="13162 I-8 BUSINESS", cat="MH"))
        s78, s20 = mk(1, 2021, addr="13162 I-8 BUSINESS 78", cat="SFD"), mk(2, 2021, addr="13162 I-8 BUSINESS 20", cat="SFD")
        rows = [mk(1, 2021, trk="PDS2021-MHPARK-000057", addr="13162 I-8 BUSINESS 43", cat="MH"), mk(2, 2021, trk="PDS2021-MHPARK-000057", addr="13162 I-8 BUSINESS", cat="MH")]
        nonmh = [mk(1, 2021, trk="PDS2021-MHPARK-000057", addr="13162 I-8 BUSINESS 43", cat="SFD"), mk(2, 2021, trk="PDS2021-MHPARK-000057", addr="13162 I-8 BUSINESS", cat="SFD")]
        return all_ok([expect("78 vs 20", rr(m78, m20), "unit_ne"), expect("78 vs none", rr(m78, m0), "umiss"), expect("non-MH: part of the street name", rr(s78, s20), "ne"),
                       expect("census: one park address, no project number", len(ref.effective_tokens(rows[0], ref.build_context(rows))[0]), 1),
                       expect("census control: non-MH rows are two addresses", len(ref.effective_tokens(nonmh[0], ref.build_context(nonmh))[0]), 0),
                       expect("R7 street key", ref._row_key(rows[0]) == ref._row_key(rows[1]), True)])

    @check("W2  convention 23: STREET_ADDRESS missing and PROJECT_NAME holding a house number and a suffixed street: that is the address (A-TOWN `1879 S UNION ST` vs `1859 S UNION ST`: ne)")
    def _():
        rr = ref.record_address_relation
        a = mk(1, 2021, addr="A-TOWN: AREA G", proj="1879 S UNION ST, ANAHEIM, CA 92805")
        b = mk(2, 2021, addr="A-TOWN: AREA G", proj="1859 S UNION ST 29,30,31")
        c = mk(3, 2021, addr="A-TOWN: AREA G", proj="A-TOWN AREA G PHASE")
        d = mk(4, 2021, addr="5 OAK ST", proj="1859 S UNION ST")
        same = dict(trk="B21-1", addr="A-TOWN: AREA G", proj="1879 S UNION ST", bp=("2021-05-01", 1))
        R = run([mk(1, 2021, **same), mk(2, 2021, **same)])
        al = mk(1, 2021, trk="20-056", addr="", proj="1109 EVELYN AVE", ent=("2020-11-09", 1), juris="ALBANY")
        bl = mk(2, 2022, trk="20210215 A", addr="", proj="1109 EVELYN AVE", ent=("2020-11-09", 1), juris="ALBANY")
        return all_ok([expect("different projects", rr(a, b), "ne"), expect("no house number in PROJECT_NAME: still missing", rr(a, c), "m"),
                       expect("a house number without a street suffix is no address", rr(mk(6, 2021, addr="A-TOWN: AREA G", proj="4 PLEX PROJECT"), mk(7, 2021, addr="A-TOWN: AREA G", proj="4 PLEX PROJECT")), "m"),
                       expect("a real address wins", rr(d, mk(5, 2021, addr="5 OAK ST")), "eq"), expect("R3: identical rows deduplicate (address names the unit)", row_outs(R), {1: "kept", 2: "deduplicated"}),
                       expect("C6-11 gate reads the PROJECT_NAME address", verdict(al, bl), "SAME")])

    @check("W3  R7: a shared parcel and the same street name link `315 1/2-1/4 S AVENUE 20` and `315 AVENUE 20` although the address relation is not eq")
    def _():
        p = mk(1, 2018, addr="315 AVENUE 20", apn="5447031008", bp=("2018-09-21", 2))
        u = mk(2, 2020, addr="315 1/2-1/4 S AVENUE 20", apn="5447031008", bp=("2018-09-21", 1))
        return all_ok([expect("address relation", ref.record_address_relation(p, u) != "eq", True), expect("R7 blanks the unit row", units(run([p, u], p7="on")), {(2018, P): 2})])

    @check("W4  convention 16 and 19 confirmed: `Canyon` is the last suffix word (`Old Topanga Canyon` vs `Old Topanga Canyon Rd` is pre); a parenthesized id splits off (`HIST-184097  (B22-0529)`)")
    def _():
        a = mk(1, 2021, trk="B21-1", addr="3101 OLD TOPANGA CANYON", apn="111-222-333")
        b = mk(2, 2022, trk="B21-1", addr="3101 OLD TOPANGA CANYON RD", apn="111-222-333")
        c = mk(3, 2022, trk="B21-1", addr="3101 OLD TOPANGA CANYON RD", apn="111-222-444")
        return all_ok([expect("last suffix word", ref.parse_address("3101 Old Topanga Canyon")["suffix"], "CYN"), expect("pre", ref.address_relation(a["STREET_ADDRESS"], c["STREET_ADDRESS"]), "pre"),
                       expect("one street's words equal the other's minus a trailing suffix word: pre", ref.relate(a, b, ref.Ctx()).components["address"], "pre"),
                       expect("parenthesized id", permit_rel("HIST-184097  (B22-0529)", "B22-0529"), "equal"),
                       expect("split", [t["text"] for t in ref.permit_tokens("HIST-184097  (B22-0529)")], ["HIST-184097", "(B22-0529)"])])

    @check("X1  Revision 113: a per-case `project_unit_reconcile` entry overrides C6-20 and routes its pair to R7 (Kinney Way: two project rows of 6 count once)")
    def _():
        a = mk(1, 2019, addr="661-685 S KINNEY WAY", apn="03713042", cat="5+", bp=("2019-11-08", 6))
        b = mk(2, 2020, addr="661-685 S KINNEY WAY", apn="93406224", cat="SFA", bp=("2019-11-08", 6))
        with_entry = units(run([a, b], [entry(a, b, P, "project_unit_reconcile")], p7="on"))
        other = mk(3, 2020, addr="9 OTHER ST", proj="GROUP", bp=("2019-11-08", 6))
        third = mk(4, 2021, addr="11 OTHER ST", proj="GROUP", bp=("2019-11-08", 6))
        return all_ok([expect("entry: R7 merges the pair", with_entry, {(2019, P): 6}),
                       expect("no entry: two project rows stay (C6-20)", units(run([other, third], p7="on")), {(2019, P): 12})])

    @check("X2  Revision 113: convention 20's unit letter applies to R7's street key (`12770 TORCH ST E` links to `12770 N TORCH ST` on one parcel)")
    def _():
        p = mk(1, 2021, addr="12770 N TORCH ST", apn="8550-005-024", bp=("2021-01-19", 4))
        u = mk(2, 2022, addr="12770 TORCH ST E", apn="8550-005-024", bp=("2021-01-19", 1))
        d = mk(3, 2022, addr="12770 TORCH ST D", apn="8550-021-056", co=("2022-12-13", 1))
        u_no_census = units(run([p, u], p7="on"))
        return all_ok([expect("census: E is a unit letter, linked, unit row blanked", units(run([p, u, d], p7="on")).get((2021, P)), 4),
                       expect("no letter units at the house: E is a directional, no link", u_no_census, {(2021, P): 5})])

    @check("X3  a bare fraction after a dash borrows the whole number: `315 1/2-1/4` holds 315 1/2 and 315 1/4; `233-233 1/2` holds 233 and 233 1/2")
    def _():
        a, b = ref.parse_address("315 1/2-1/4 S AVENUE 20"), ref.parse_address("233-233 1/2 E AVENUE 38")
        return all_ok([expect("315", a["nums"], ("315 1/2", "315 1/4")), expect("233", b["nums"], ("233", "233 1/2")),
                       expect("315 1/4 held", ref._range_linked("315 1/4 S AVENUE 20", "315 1/2-1/4 S AVENUE 20"), True),
                       expect("plain 315 not held", ref._range_linked("315 S AVENUE 20", "315 1/2-1/4 S AVENUE 20"), False),
                       expect("range 12-16 unchanged", ref._range_linked("14 MAIN ST", "12-16 MAIN ST"), True)])

    @check("Y1  C6-21: two SAME same-filing records holding the same off-year value count once even when their only id is a project number (Chino 16117 Linden Ln); empty id sets never fire C6-11 (b)")
    def _():
        pn = [mk(1, 2025, trk="20312", addr="16117 LINDEN LN", apn="111-222-333", proj="B24-1659", notes="a", ent=("2022-10-17", 1), bp=("2024-09-18", 1)),
              mk(2, 2025, trk="20312", addr="16117 LINDEN LN", apn="111-222-333", proj="B24-1659", ent=("2022-10-17", 1), bp=("2024-09-18", 1), co=("2025-05-06", 1)),
              mk(3, 2025, trk="20312", addr="16108 SPICEBUSH LN", apn="111-222-334", bp=("2024-10-01", 1)),
              mk(4, 2025, trk="20312", addr="16109 SPICEBUSH LN", apn="111-222-335", bp=("2024-10-02", 1))]
        R = run(pn)
        e1 = mk(1, 2025, addr="9 ELM ST", apn="111-222-333", ent=("2025-01-02", 1))
        e2 = mk(2, 2025, addr="9 ELM ST", apn="111-222-334", ent=("2025-01-02", 1))
        return all_ok([expect("entitlement counted once", {k: v for k, v in units(R).items() if k[1] == E}, {(2022, E): 1}),
                       expect("two empty id sets are not the same permit", ref.relate(e1, e2, ref.Ctx()).verdict, "TWO_UNITS")])

    @check("Z1  C6-22: no unit holds two records that are two projects; a chain through permit-less records does not join them (Clovis CMBM-000378-2017 vs CMBM-000380-2017)")
    def _():
        d = ("2020-02-13", 12)
        a = mk(1, 2020, trk="CMBM-000378-2017", addr="1170 SANTA ANA AVE", apn="49954029", cat="5+", co=d)
        b = mk(2, 2020, trk="CMBM-000380-2017", addr="1170 SANTA ANA AVE", apn="49954029", cat="5+", co=("2020-02-13", 8))
        z1 = mk(3, 2019, addr="1170 SANTA ANA AVE", apn="49954029", cat="5+", co=d)
        z2 = mk(4, 2019, addr="1170 SANTA ANA AVE", apn="49954029", cat="5+", co=("2020-02-13", 8))
        R = run([a, b, z1, z2])
        return all_ok([expect("A and B are two projects", R.rel[(1, 2)].verdict, "TWO_UNITS"), expect("apart", R.cluster[1] != R.cluster[2], True),
                       expect("no cluster holds both", any(1 in m and 2 in m for m in R.members.values()), False)])

    @check("Z2  convention 10 amended: a trailing token equal to the house number plus one letter is that letter's designator (`5800 TEHAMA AVE 5800A`: umiss; C6-11 (a) does not merge it)")
    def _():
        ar = ref.address_relation
        a = mk(1, 2020, trk="PLN20-060", addr="5800 TEHAMA AVE", ent=("2020-02-27", 1), juris="RICHMOND")
        b = mk(2, 2020, trk="B20-00547", addr="5800 TEHAMA AVE 5800A", ent=("2020-02-27", 1), bp=("2020-06-22", 1), juris="RICHMOND")
        return all_ok([expect("designator", ref.parse_address("5800 TEHAMA AVE 5800A")["unit"], (("UNIT", "A"),)), expect("umiss", ar("5800 TEHAMA AVE", "5800 TEHAMA AVE 5800A"), "umiss"),
                       expect("5800A vs 5800B", ar("5800 TEHAMA AVE 5800A", "5800 TEHAMA AVE 5800B"), "unit_ne"),
                       expect("C6-11 (a) does not merge", verdict(a, b) != "SAME", True)])

    @check("A1  J3 narrowed: a prefix difference is formatting only when one side has none, the prefixes differ by one letter or one contains the other")
    def _():
        eq = [("BFT20-0156", "BF20-0156"), ("SRP-01774-2020", "SPR-01774-2020"), ("BLDG-24386", "24386"), ("BCB1718826", "BB1718826"), ("BP49946-18rev", "49946-18rev")]
        ne = [("RPPL2020000839", "PRJ2020-000839"), ("PHCR2018-00082", "CBNR2018-00082")]
        pc = ref._prefix_compatible
        return all_ok([expect(a + "~" + b, permit_rel(a, b), "equal") for a, b in eq] + [expect(a + "~" + b, permit_rel(a, b), "differs") for a, b in ne]
                      + [expect("swap", pc("SRP", "SPR"), True), expect("contained", pc("BFT", "BF"), True), expect("different", pc("RPPL", "PRJ"), False), expect("two letters off", pc("ABCD", "ABEF"), False)])

    @check("A2  a suffix word first in a street takes its standard form: `3831 West Avenue K-10` = `3831 W Ave K-10` (Lancaster)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Lancaster", ar("3831 West Avenue K-10", "3831 W Ave K-10"), "eq"), expect("numbered avenue", ar("315 S AVENUE 20", "315 S AVE 20"), "eq"),
                       expect("different avenue", ar("3831 W Avenue K-10", "3831 W Ave K-11"), "ne")])

    @check("A3  parcel-shaped ids are groups of 3 to 4 digits only: a bare 10-digit permit is a permit (Bakersfield 1800002036)")
    def _():
        a = mk(1, 2018, trk="1800002036", addr="5121 POMERADO WAY", apn="1800002036", bp=("2018-03-16", 1))
        b = mk(2, 2018, trk="1800002036", addr="5121 POMERADO WAY", apn="58330301001", bp=("2018-03-16", 1))
        c = mk(3, 2018, trk="6313-022-001", addr="4303 E 52ND ST", apn="1", bp=("2018-03-16", 1))
        return all_ok([expect("10-digit id kept as a permit", [t["text"] for t in ref._house_ids(a, ref.Ctx())], ["1800002036"]),
                       expect("grouped parcel shape dropped", ref._house_ids(c, ref.Ctx()), [])])

    @check("B1  C6-17 / T4-15(b): cells of a pair kept separate by a per-case `two_units` verdict carry the flag `two_units`")
    def _():
        a = mk(1, 2021, addr="9 ELM ST", notes="front", bp=("2021-05-01", 1))
        b = mk(2, 2021, addr="9 ELM ST", notes="rear", bp=("2021-05-01", 1))
        R = run([a, b], [entry(a, b, P, "two_units")])
        R2 = run([a, b])
        return all_ok([expect("both cells flagged", (cell_outs(R)[(1, P)], cell_outs(R)[(2, P)]), ("flagged:two_units", "flagged:two_units")), expect("both counted", units(R), {(2021, P): 2}),
                       expect("no entry: no flag", cell_outs(R2)[(1, P)], "kept")])

    @check("B2  item 5: `Unit #B` equals `#B` (designator B); `BLDG# F` vs `BLDG# A` differ (C6-19)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Tamarack", ar("8712 TAMARACK WAY, Unit #B, BUENA PARK, CA 90620", "8712 Tamarack #B"), "pre"), expect("BLDG#", ar("891 CEMO CIR BLDG# F", "891 CEMO CIR BLDG# A"), "unit_ne"),
                       expect("the # is no part of the identifier", ref.parse_address("8712 TAMARACK WAY, Unit #B")["unit"], (("UNIT", "B"),))])

    @check("B3  fix task 3: a leading `-` before the house number is stripped (`- 109 Silang St`)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Silang", ar("- 109 Silang St", "109 Silang St"), "eq"), expect("paren", ar("(1158 EVELYN DR", "1158 EVELYN DR"), "eq")])

    @check("B4  item 2: a trailing letters-only word drops and `/` splits (South Pasadena `23-41` = `2341-HDP/DRX/VAR/TRP`; Thousand Oaks `2019 -5302`; Redondo `20222585-M`)")
    def _():
        return all_ok([expect("South Pasadena", permit_rel("23-41", "2341-HDP/DRX/VAR/TRP"), "equal"), expect("Thousand Oaks", permit_rel("2019-70738-ADUD/ 2019-5302-B", "2019 -5302"), "equal"),
                       expect("Redondo", permit_rel("20222585", "20222585-M"), "equal"), expect("a middle code stays (C6-13)", permit_rel("PDS2020-RESPRI-000289", "PDS2020-SPRI-000289"), "differs")])

    @check("B5  convention 16: `13670 W OSBORNE ST` vs `13670 OSBORNE PL` is ne, and pre when parcel and permit are equal")
    def _():
        a = mk(1, 2021, trk="B21-1", addr="13670 W OSBORNE ST", apn="111-222-333")
        b = mk(2, 2022, trk="B21-1", addr="13670 OSBORNE PL", apn="111-222-333")
        c = mk(3, 2022, trk="B21-1", addr="13670 OSBORNE PL", apn="111-222-444")
        return all_ok([expect("plain", ref.address_relation(a["STREET_ADDRESS"], b["STREET_ADDRESS"]), "ne"), expect("pre", ref.relate(a, b, ref.Ctx()).components["address"], "pre"),
                       expect("parcels differ", ref.relate(a, c, ref.Ctx()).components["address"], "ne")])

    @check("B6  item 4(A): a `0000` suffix is tolerated as well as `000` (Big Bear Lake `030610113` = `306101130000`)")
    def _():
        pr = ref.parcel_relation
        return all_ok([expect("0000", pr("030610113", "", "306101130000", ""), "equal"), expect("000", pr("071270048", "", "71270048000", ""), "equal"), expect("other suffix", pr("030610113", "", "306101130001", ""), "differs")])

    @check("B7  C6-13 extended: a letters-only word between two numbers stays part of the id whatever the separator (Palm Springs `5.1449 PD-389` = `5.1449-PD389`; `PD-389` vs `PD-390` differ)")
    def _():
        return all_ok([expect("Palm Springs", permit_rel("5.1449 PD-389", "5.1449-PD389"), "equal"), expect("separators", permit_rel("5.1449 PD.389", "5.1449 PD-389"), "equal"),
                       expect("PD-389 vs PD-390", permit_rel("PD-389", "PD-390"), "differs"), expect("word between numbers", permit_rel("5.1449 PD 389", "5.1449 XY 389"), "differs"),
                       expect("end words still drop", permit_rel("20222585", "20222585 M"), "equal")])

    @check("B8  C6-15 / C6-19: `8538 Cedar St, BLD #1/#2/#3` are different designators; the generic `8538 Cedar Street` record belongs to one of them (the first), the others keep their cells (Bellflower)")
    def _():
        ar = ref.address_relation
        g = mk(1, 2018, addr="8538 CEDAR STREET", apn="7162-021-038", ent=("2018-12-18", 5))
        u1 = mk(2, 2021, addr="8538 CEDAR ST, BLD #1", apn="7162-021-038", ent=("2018-12-18", 2), bp=("2021-02-03", 1))
        u2 = mk(3, 2021, addr="8538 CEDAR ST, BLD #2", apn="7162-021-038", ent=("2018-12-18", 2), bp=("2021-02-03", 1))
        u3 = mk(4, 2021, addr="8538 CEDAR ST, BLD #3", apn="7162-021-038", ent=("2018-12-18", 1), bp=("2021-02-03", 1))
        R = run([g, u1, u2, u3])
        return all_ok([expect("#1 vs #2", ar("8538 CEDAR ST, BLD #1", "8538 CEDAR ST, BLD #2"), "unit_ne"),
                       expect("only one unit is related to the generic record", sum(1 for s in (2, 3, 4) if R.cluster[s] == R.cluster[1] or s in R.near.get(1, ())), 1),
                       expect("#2 keeps its entitlement", cell_outs(R)[(3, E)].split(":")[0] in ("relocated", "kept", "flagged"), True)])

    @check("C1  item 5: `Unit #B` equals `#B` in every shape (comma segment, plain, `Unit# B`, `# B`); `BLDG D` equals `#D`; different kinds with one identifier differ")
    def _():
        ar = ref.address_relation
        return all_ok([expect("comma", ar("8712 TAMARACK WAY, Unit #B, BUENA PARK, CA 90620", "8712 Tamarack WAY #B"), "eq"), expect("plain", ar("8712 TAMARACK WAY UNIT #B", "8712 TAMARACK WAY #B"), "eq"),
                       expect("glued", ar("8712 TAMARACK WAY UNIT# B", "8712 TAMARACK WAY #B"), "eq"), expect("hash space", ar("8712 TAMARACK WAY # B", "8712 TAMARACK WAY #B"), "eq"),
                       expect("BLDG D vs #D", ar("1231 Pine Rock Drive BLDG D", "1231 Pine Rock Dr. #D"), "eq"), expect("BLDG vs UNIT", ar("1231 PINE ROCK DR BLDG D", "1231 PINE ROCK DR UNIT D"), "unit_ne"),
                       expect("different letters", ar("1231 PINE ROCK DR BLDG D", "1231 PINE ROCK DR #E"), "unit_ne")])

    @check("C4  item 5 / C6-19: `BLDG#` letters give `unit_ne` also in a comma segment of a multi-line address (Cemo Cir)")
    def _():
        ar = ref.address_relation
        a, b = "2220 CEMO CIR, BLDG# F\nGOLD RIVER, CA 95670", "2220 CEMO CIR, BLDG# A\nGOLD RIVER, CA 95670"
        return all_ok([expect("F vs A", ar(a, b), "unit_ne"), expect("F vs F", ar(a, a), "eq"), expect("unit read", ref.parse_address(a)["unit"], (("BLDG", "F"),))])

    @check("C5  fix task 3: any leading punctuation before the house number is stripped (`- 109`, `-109`, `(-109`, `* 109`, `; 109`, a bullet)")
    def _():
        ar = ref.address_relation
        return all_ok([expect(s, ar(s + " Silang St", "109 Silang St"), "eq") for s in ("- 109", "-109", "(-109", "* 109", "; 109", "• 109", "#109")])

    @check("C6  a street named by a direction without suffix: `2 North` = `2 North Rd` (pre); `2 North Rd` vs `2 South Rd` differ")
    def _():
        ar = ref.address_relation
        return all_ok([expect("pre", ar("2 North Rd", "2 North"), "pre"), expect("eq", ar("2 North Rd", "2 NORTH ROAD"), "eq"), expect("south", ar("2 North Rd", "2 South Rd"), "ne")])

    @check("D1  convention 16 refined: one street's words equal the other's minus a trailing suffix word reads pre (Silver Spur, Old Topanga Canyon); different final suffix words and different directionals stay ne")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Silver Spur", ar("620 SILVER SPUR UNIT A", "620 SILVER SPUR WAY UNIT A"), "pre"), expect("Topanga", ar("3101 Old Topanga Canyon", "3101 Old Topanga Canyon Rd"), "pre"),
                       expect("reverse", ar("3101 Old Topanga Canyon Rd", "3101 Old Topanga Canyon"), "pre"), expect("Regal Canyon Dr vs Rd", ar("1038 Regal Canyon Dr", "1038 Regal Canyon Rd"), "ne"),
                       expect("Tulsa directionals", ar("20309 W TULSA ST", "20309 N TULSA LANE"), "ne"), expect("Silver Spur with different unit", ar("620 SILVER SPUR UNIT A", "620 SILVER SPUR WAY UNIT B"), "unit_ne"),
                       expect("different final suffix words after the same name", ar("620 SILVER SPUR WAY", "620 SILVER SPUR RD"), "ne")])

    @check("E1  C6-11's cell merge runs after ownership and blanks the later copy only while the earlier copy is counted (Glendale 1400 Alameda Ave: the entitlement counts once)")
    def _():
        d = ("2021-04-16", 1)
        a = mk(1, 2021, trk="PADU2101355", addr="1400 ALAMEDA AVE", cat="ADU", ent=d, juris="GLENDALE")
        b = mk(2, 2021, trk="BCB2101372", addr="1400 ALAMEDA AVE", cat="ADU", ent=d, bp=("2021-06-02", 1), juris="GLENDALE")
        c = mk(3, 2022, trk="BCB2101372", addr="1400 ALAMEDA AVE, Unit A", cat="ADU", ent=d, juris="GLENDALE")
        R = run([a, b, c])
        return all_ok([expect("units", {k: v for k, v in units(R).items() if k[1] == E}, {(2021, E): 1}),
                       expect("cells", {k: v for k, v in cell_outs(R).items() if k[1] == E}, {(1, E): "kept", (2, E): "deduplicated", (3, E): "blanked"})])

    @check("E2  item 5: a doubled hash is the same designator (`##401 1/2` = `#401 1/2`, Santa Barbara 401 Old Coast)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Santa Barbara", ar("401 OLD COAST, ##401 1/2, SANTA BARBARA, CA", "401 OLD COAST HWY #401 1/2"), "pre"), expect("plain", ar("5 OAK ST ##5", "5 OAK ST #5"), "eq"),
                       expect("no # in the identifier", ref.parse_address("5 OAK ST ##5")["unit"], (("#", "5"),))])

    @check("E5  convention 16: no fuzzy suffix matching; a stray word after the suffix keeps the missing-suffix `pre` out (Ione `1348 RIVER RUN CICLE` vs `1348 RIVER RUN CIRCLE`)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("CICLE", ar("1348 RIVER RUN CICLE", "1348 RIVER RUN CIRCLE"), "ne"), expect("Silver Spur still pre", ar("620 SILVER SPUR WAY", "620 SILVER SPUR"), "pre")])

    @check("E6  convention 21 + C6-19: a letter range after the suffix is one designator; `C - D` against the list `A - B; ...` reads unit_ne (LA 2637 S Garth Ave)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("C - D vs list", ar("2637 S GARTH AVE C - D", "2637 S GARTH AVE A - B; 2637 S GARTH AVE C - D"), "unit_ne"),
                       expect("A - B vs list", ar("2637 S GARTH AVE A - B", "2637 S GARTH AVE A - B; 2637 S GARTH AVE C - D"), "eq")])

    @check("E7  C6-11: the stage-conflict limit does not apply when the records share a completion event (Bradbury 11 Deodar Ln `AR 15-010` vs `BPC 4134`)")
    def _():
        mkb = lambda s, trk, ent, bp, co: mk(s, 2025, trk=trk, addr="11 Deodar Ln.", apn="8527-003-004", ent=ent, bp=bp, co=co, juris="BRADBURY")
        a = mkb(1, "AR 15-010", ("2015-11-18", 1), ("2016-01-05", 1), ("2025-03-06", 1))
        b = mkb(2, "BPC 4134", ("2025-11-18", 1), ("2025-02-13", 1), ("2025-03-06", 1))
        c = mkb(3, "BPC 4134", ("2025-11-18", 1), ("2025-02-13", 1), ("2025-03-07", 1))
        return all_ok([expect("shared completion: one house", verdict(a, b), "SAME"), expect("no shared completion: two", verdict(a, c), "TWO_UNITS")])

    @check("E8  C6-23: a per-case entry applies to the stage it names only (Placentia 528 Sunrise St: a permit-stage entry does not make the entitlements one unit)")
    def _():
        a = mk(1, 2021, trk="ADU 2020-07", addr="528 SUNRISE ST., UNIT A", apn="339-322-38", ent=("2020-11-01", 1), bp=("2020-11-16", 1), co=("2021-08-16", 1))
        b = mk(2, 2020, trk="ADU 2020-07", addr="528 SUNRISE ST.", apn="339-322-38", ent=("2021-11-15", 1), bp=("2020-11-16", 1))
        R = run([a, b], [entry(a, b, P, "one_unit_concat_notes")])
        return all_ok([expect("entitlements", {k: v for k, v in cell_outs(R).items() if k[1] == E}, {(1, E): "relocated:2020", (2, E): "relocated:2021"}),
                       expect("permit is one unit", cell_outs(R)[(1, P)], "blanked")])

    @check("E9  C6-23: a J1 group is connected by SAME links between records, so a chain through a record with no cell at the stage joins (Walnut 528 Green River Rd)")
    def _():
        a = mk(1, 2025, trk="2022-050", addr="528 GREEN RIVER RD", apn="111-111-111", bp=("2022-10-31", 1))
        c = mk(2, 2024, trk="2022-050", addr="528 GREEN RIVER RD", co=("2024-03-04", 1))
        b = mk(3, 2023, trk="2022-050", addr="528 GREEN RIVER RD", apn="222-222-222", bp=("2022-01-31", 1))
        R = run([a, b, c])
        return expect("permits", {k: v for k, v in cell_outs(R).items() if k[1] == P}, {(1, P): "blanked", (3, P): "relocated:2022"})

    @check("E10 C6-23: `several_in_year_owners` is decided after ownership drops links (Stanislaus County Howard Rd: the non-owner of the third record carries no flag)")
    def _():
        a = mk(1, 2023, trk="BLD1", addr="2500 HOWARD RD", apn="021-013-003", bp=("2023-04-18", 1))
        b = mk(2, 2023, trk="BLD2", addr="2500 HOWARD RD", apn="021-013-003", bp=("2023-04-18", 1))
        g = mk(3, 2022, trk="", addr="2500 HOWARD RD", apn="021-013-003", bp=("2022-01-19", 1))
        R = run([a, b, g])
        return expect("flags", {k: v for k, v in cell_outs(R).items() if k[1] == P}, {(1, P): "flagged:several_in_year_owners", (2, P): "kept", (3, P): "flagged:several_in_year_owners"})

    @check("E11 convention 16: `WY` is the Publication 28 variant of `WAY` (Stanislaus `4801 NORMA WAY` vs `4801 Norma Wy.`: NEAR link, both in-year permits flag)")
    def _():
        a = mk(1, 2023, trk="BLD1", addr="4801 NORMA WAY", apn="1-1", bp=("2023-03-01", 1), juris="STANISLAUS COUNTY")
        b = mk(2, 2022, trk="", addr="4801 Norma Wy.", apn="1-1", bp=("2022-03-01", 1), cat="SFD", juris="STANISLAUS COUNTY")
        R = run([a, b])
        return all_ok([expect("same street", ref.address_relation("4801 NORMA WAY", "4801 Norma Wy."), "eq"),
                       expect("flags", {k: v for k, v in cell_outs(R).items() if k[1] == P}, {(1, P): "flagged:several_in_year_owners", (2, P): "flagged:several_in_year_owners"})])

    @check("E12 convention 24: a hyphen between house number and street is punctuation (Madera `822 - OVERSTONE AVE`, Richmond `3130- FAIRMEDE DR`); a hyphen joining two numbers stays a range")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Madera", ar("822 - OVERSTONE AVE", "822 Overstone Avenue, Madera"), "eq"), expect("Richmond", ar("3130- FAIRMEDE DR UNIT 2", "3130 FAIRMEDE DR UNIT 2"), "eq"), expect("the hyphen is no word of the street", ref.parse_address("822 - OVERSTONE AVE")["core"], ("OVERSTONE",)),
                       expect("range stays", ref.parse_address("12-16 MAIN ST")["nums"], ("12", "16")), expect("letter after hyphen still a unit", ar("15977-A SHANNON RD", "15977 SHANNON RD"), "umiss")])

    @check("E13 convention 18: a single letter after the suffix before a locality tail is a designator (Long Beach `490 55TH ST A LONG BEACH CA 90805`)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("same designator", ar("490 55TH ST A LONG BEACH CA 90805", "490 55TH ST A, Long Beach, CA 90805"), "eq"),
                       expect("designator missing on one side", ar("490 55TH ST A LONG BEACH CA 90805", "490 55TH ST, Long Beach"), "umiss"),
                       expect("city alone is no designator", ar("5 OAK ST SACRAMENTO CA 95814", "5 OAK ST"), "eq")])

    @check("E14 convention 22: a number right after HIGHWAY, HWY, ROUTE or SR is the route, part of the street (`25849 HIGHWAY 74`); a space number after it is the designator")
    def _():
        pa = lambda s: ref.parse_address(s, True)
        return all_ok([expect("route", pa("25849 HIGHWAY 74")["unit"], ()), expect("route and space", pa("25849 HWY 74 12")["unit"], (("UNIT", "12"),)),
                       expect("I-8 BUSINESS 78", pa("13162 I-8 BUSINESS 78")["unit"], (("UNIT", "78"),)), expect("different routes", ref.address_relation("25849 HIGHWAY 74", "25849 HWY 79"), "ne")])

    @check("E15 item 5: a list or range holds a set of numbers whatever the order (Fortuna `1498/1496/1494/1492 Rohnerville Rd`; San Juan Capistrano `26378 &26384` vs `26384 & 26378`); the pair is found by any of its numbers")
    def _():
        ar = ref.address_relation
        a = mk(1, 2019, trk="19-011", addr="1498/1496/1494/1492 Rohnerville Rd", apn="203-302-016", cat="2 to 4", ten="Renter", bp=("2019-01-14", 4), juris="FORTUNA")
        b = mk(2, 2018, trk="", addr="1492/1494/1496/1498 ROHNERVILLE RD", apn="203-302-016", cat="2 to 4", ten="Renter", bp=("2018-03-19", 4), juris="FORTUNA")
        c = mk(3, 2020, trk="B20-1363 & B20-1364", addr="26378 &26384 Paseo Lluvia", apn="T1", bp=("2020-11-24", 2), juris="SAN JUAN CAPISTRANO")
        d = mk(4, 2021, trk="B20-1363, & B20-1364", addr="26384 & 26378 Paseo Lluvia", apn="T1", bp=("2021-01-04", 2), juris="SAN JUAN CAPISTRANO")
        Rf, Rc = run([a, b]), run([c, d])
        return all_ok([expect("reversed list", ar("1498/1496/1494/1492 Rohnerville Rd", "1492/1494/1496/1498 ROHNERVILLE RD"), "eq"), expect("ampersand list", ar("26378 &26384 Paseo Lluvia", "26384 & 26378 Paseo Lluvia"), "eq"),
                       expect("different set", ar("12/14 MAIN ST", "12/16 MAIN ST"), "ne"),
                       expect("Fortuna linked", Rf.rel[(1, 2)].verdict, "SAME"), expect("Capistrano linked", Rc.rel[(3, 4)].verdict, "SAME")])

    @check("E16 convention 25(d): candidate pairs are found with the street name's internal spaces removed (Hawaii `MAUNALOA`/`MAUNA LOA`, `Brookhollow`/`B Brook Hollow`)")
    def _():
        outs = []
        for i, (x, y) in enumerate([("100 MAUNALOA ST", "100 MAUNA LOA ST"), ("9 Brookhollow Ln", "9 B Brook Hollow Ln"), ("7 DE BELL AVE", "7 DeBell Ave")]):
            R = run([mk(1, 2021, addr=x, bp=("2021-03-01", 1)), mk(2, 2022, addr=y, co=("2022-03-01", 1))])
            outs.append(expect("pair %d found" % i, (1, 2) in R.rel, True))
        return all_ok(outs)

    @check("E17 convention 14: periods and quotes drop, so `17100 A Ln.` = `17100 A Ln` and `2816 'D' Ave.` = `2816 D Ave` (the letter is the street, not a unit)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("Huntington Beach", ar("17100 A Ln.", "17100 A Ln"), "eq"), expect("National City", ar("2816 'D' Ave.", "2816 D Ave"), "eq"),
                       expect("a letter before a named street is still a unit", ar("150 B Well Water Ln.", "150B Well Water Ln"), "eq")])

    @check("E18 convention 25(a) + rule 2: Oxnard `2117 HUGHES OXNARD, CA` links `2117 HUGHES DR` (`pre`), so two in-year completions of one unit both flag (292609, 859236)")
    def _():
        a = mk(1, 2020, trk="20-131-82", addr="2117 HUGHES OXNARD, CA", apn="219-0-025-210", ent=("2020-08-19", 1), juris="OXNARD")
        b = mk(2, 2022, addr="2117 HUGHES", apn="219-0-025-210", co=("2022-01-27", 1), juris="OXNARD")
        c = mk(3, 2021, addr="2117 Hughes Drive", apn="2190025210", co=("2021-01-27", 1), juris="OXNARD")
        R = run([a, b, c])
        return expect("completions", {k: v for k, v in cell_outs(R).items() if k[1] == C}, {(2, C): "flagged:several_in_year_owners", (3, C): "flagged:several_in_year_owners"})

    @check("E3  C6-11: neither (a) nor (b) applies when any stage holds different dates or counts (Los Altos 588741 `SB922-0011` vs `BLD23-01068`)")
    def _():
        a = mk(1, 2023, trk="SB922-0011", addr="355 LOS ALTOS AVE", cat="ADU", ent=("2023-06-07", 1), bp=("2023-09-01", 1), juris="LOS ALTOS")
        b = mk(2, 2023, trk="BLD23-01068", addr="355 LOS ALTOS AVE", cat="ADU", ent=("2023-08-22", 1), bp=("2023-09-01", 1), juris="LOS ALTOS")
        c = mk(3, 2023, trk="BLD23-01068", addr="355 LOS ALTOS AVE", cat="ADU", bp=("2023-09-01", 1), juris="LOS ALTOS")
        return all_ok([expect("different entitlement dates: stays two", verdict(a, b), "TWO_UNITS"), expect("a stage on one record only is fine", verdict(a, c), "SAME")])

    @check("E4  C6-11: a shared entitlement does not rescue a permit stage with different dates (Los Altos 94841 `BLD19-00298` vs 885995 `ADU19-0008`, permits 2020-09-29 vs 2019-04-09)")
    def _():
        a = mk(1, 2020, trk="BLD19-00298", addr="200 LYELL ST", cat="ADU", ent=("2019-04-09", 1), bp=("2020-09-29", 1), juris="LOS ALTOS")
        b = mk(2, 2019, trk="ADU19-0008", addr="200 LYELL ST", cat="ADU", ent=("2019-04-09", 1), bp=("2019-04-09", 1), juris="LOS ALTOS")
        c = mk(3, 2019, trk="ADU19-0008", addr="200 LYELL ST", cat="ADU", ent=("2019-04-09", 1), juris="LOS ALTOS")
        return all_ok([expect("permit dates differ: stays two", verdict(a, b), "TWO_UNITS"), expect("permit on one record only: one house", verdict(a, c), "SAME")])

    @check("F1  C6-24: P6 compares an interpreted cell by its interpreted date (Placentia 2234 California St: the 2023 SFD entitlement entered 2028-07-10, interpreted 2018-07-10, is the 2022 copy's second copy)")
    def _():
        common = dict(apn="336-291-01", prior="336-291-01", proj="California Home", juris="PLACENTIA")
        rows = [mk(1, 2022, trk="TPM 2018-201", addr="2234 California", cat="ADU", ent=("2018-07-10", 1), bp=("2022-08-24", 1), **common),
                mk(2, 2022, trk="TPM 2018-201", addr="2234 California", ent=("2018-07-10", 1), bp=("2022-08-24", 1), **common),
                mk(3, 2023, trk="TPM 2018-201, SPR", addr="2234 California St", ent=("2028-07-10", 1), bp=("2022-08-24", 1), co=("2023-08-01", 1), **common),
                mk(4, 2023, trk="TPM 2018-201, SPR, ADU", addr="2234 California St", cat="ADU", ent=("2018-07-10", 1), bp=("2022-08-24", 1), co=("2023-08-01", 1), **common)]
        fix = {"JURIS_NAME": "PLACENTIA", "CNTY_NAME": "Test", "YEAR": "2023", "APN": "336-291-01", "STREET_ADDRESS": "2234 California St",
               "JURS_TRACKING_ID": "TPM 2018-201, SPR", "PROJECT_NAME": "California Home", "UNIT_CAT": "SFD", "TENURE": "Owner",
               "stage": "entitlement", "date_as_entered": "2028-07-10", "interpreted_date": "2018-07-10", "reason": "2 for 1"}
        R = ref.run(rows, ref.Disambiguation(()), (fix,), "off")
        ent = {k: v for k, v in cell_outs(R).items() if k[1] == E}
        return all_ok([expect("entitlements", ent, {(1, E): "relocated:2018", (2, E): "relocated:2018", (3, E): "blanked", (4, E): "blanked"}),
                       expect("rule of the blanked copy", (R.cell_at[(3, E)].rule, R.cell_at[(3, E)].related), ("stale_carrier", 2)),
                       expect("entered date kept", R.cell_at[(3, E)].date, "2028-07-10")])

    # ---- G: convention 25 (C7 settlement, 2026-11-30), address cleanup shapes; the pairs are the records of c6_24_c7/b3_pairs.json ----
    def pairs_eq(pairs):
        return all_ok([expect("%r / %r" % (a, b), ref.address_relation(a, b), "eq") for a, b in pairs])

    @check("G1  convention 25(a): a comma-form locality tail strips with or without a suffix word (Lincoln 1940 Beale Ci, 1689 Camino Verdera; Tulare 8963 Road 240, 5585 Road 37)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("1940 BEALE CI Lincoln, CA 95648", "1940 BEALE CI\nLincoln, CA 95648"), ("1689 CAMINO VERDERA Lincoln, CA 95648", "1689 CAMINO VERDERA\nLincoln, CA 95648"),
                                 ("8963 Road 240 Terra Bella, CA", "8963 Road 240\nTerra Bella, CA"), ("5585 Road 37 Alpaugh, CA 93219", "5585 Road 37\nAlpaugh, CA 93219")]),
                       expect("a different street is still different", ar("1940 BEALE CI Lincoln, CA 95648", "1940 CAMINO CIR"), "ne"),
                       expect("the tail strips whether or not the other address has a suffix word (Lincoln 1337 Matlack)", ar("1337 MATLACK LINCOLN, CA 95648", "1337 MATLACK ST, LINCOLN, CA 95648"), "pre"),
                       expect("no tail, no trim", ar("1940 BEALE CI LINCOLN", "1940 BEALE CI"), "ne")])

    @check("G2  convention 25(b): a single letter right after the house number, spaced or not, is the unit letter (Del Norte 150 B Well Water Ln; Placerville 3520 A Cedar Ravine)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("150 B Well Water Lane", "150B Well Water Lane"), ("3520A Cedar Ravine Road", "3520 A Cedar Ravine Road")]),
                       expect("another letter is another unit", ar("150 B Well Water Lane", "150 C Well Water Lane"), "unit_ne"),
                       expect("a letter that is the whole street stays the street", ar("100 A ST", "100 B ST"), "ne"),
                       expect("N stays a directional", ar("123 N MAIN ST", "123 MAIN ST"), "pre")])

    @check("G3  convention 25(c): stray brackets and parentheses drop as periods do (Dixon 2175 Lark Way])")
    def _():
        return pairs_eq([("2175 LARK WAY]", "2175   LARK WAY"), ("2175 [LARK WAY", "2175 LARK WAY"), ("2175 LARK WAY)", "2175 LARK WAY")])

    @check("G4  convention 25(d): street names compare with internal spaces removed (Garden Grove Rocking Horse; Lynwood Le Sage)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("13203 ROCKINGHORSE RD", "13203 ROCKING HORSE RD"), ("3851 LE SAGE ST", "3851 LESAGE ST")]),
                       expect("different words stay different", ar("13203 ROCKING HORSE RD", "13203 ROCKING HORN RD"), "ne")])

    @check("G5  convention 25(e): punctuation inside a designator drops (Modesto 2005 Melody Ln Lot E-11 = Lot E11)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("2005 MELODY LANE LOT E-11", "2005 Melody Lane Lot E11")]),
                       expect("another number is another lot", ar("2005 MELODY LANE LOT E-11", "2005 Melody Lane Lot E12"), "unit_ne")])

    @check("G6  convention 25(f): a comma between a directional and the street name drops (Kerman 14282 W, Monterey)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("14282 W Monterey", "14282 W, MONTEREY")]),
                       expect("the directional still counts", ar("14282 W, MONTEREY", "14282 E MONTEREY"), "ne")])

    @check("G7  convention 25(g): an Excel-glued NNN1/2 reads NNN 1/2 (Santa Ana 8221/2STolandSt, 20231/2SReneDr)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("8221/2STolandSt", "822 1/2 S Toland St"), ("20231/2SReneDr", "2023 1/2 S Rene Dr")]),
                       expect("the half is part of the number", ar("8221/2STolandSt", "822 S Toland St"), "ne")])

    @check("G8  convention 25(h): `& A` after a street is designator A (Monterey Park 500 Grandeza St & A)")
    def _():
        ar = ref.address_relation
        return all_ok([expect("& A against no designator", ar("500 GRANDEZA ST", "500 GRANDEZA ST & A"), "umiss"),
                       expect("& A against #A", ar("500 GRANDEZA ST & A", "500 GRANDEZA ST #A"), "eq"),
                       expect("& B against & A", ar("500 GRANDEZA ST & B", "500 GRANDEZA ST & A"), "unit_ne"),
                       expect("two streets stay a crossing", ar("MAIN ST & 3RD AVE", "3RD AVE & MAIN ST"), "eq")])

    @check("G9  convention 25(i): a letter after a bare suffix word is the street name, not a unit (Yucaipa 34633 Ave, H); a re-addressing note stays as entered (Del Norte 1592 Amador St Now 255 Adams Avenue)")
    def _():
        ar = ref.address_relation
        return all_ok([pairs_eq([("34633 Ave, H", "34633 Ave H"), ("34633 Ave, H", "34633 Avenue H")]),
                       expect("another letter is another street", ar("34633 Ave, H", "34633 Ave, J"), "ne"),
                       expect("the note stays", ar("1592 Amador Street Now 255 Adams Avenue", "1592 Amador Street"), "ne")])

    @check("G10 C6-15: the same UNIT_CAT is a rung before the earliest filing (Los Angeles 1609-1609 1/2 W 36th Pl: the 2023 ADU is owned by the 2021 ADU, not by the 2023 SFD)")
    def _():
        kw = dict(trk="20010-10000-05086", addr="1609-1609 1/2 W 36TH PL", juris="LOS ANGELES")
        rows = [mk(1, 2021, cat="ADU", apn="5041016012", bp=("2021-09-15", 1), **kw), mk(2, 2021, cat="SFD", apn="5041016012", bp=("2021-09-15", 1), **kw),
                mk(3, 2023, cat="SFD", apn="5041016011", bp=("2021-09-15", 1), co=("2023-11-26", 1), **kw),
                mk(4, 2023, cat="ADU", apn="5041016011", bp=("2021-09-15", 1), co=("2023-11-26", 1), **kw)]
        R = run(rows)
        return expect("permits", {k: v for k, v in cell_outs(R).items() if k[1] == P}, {(1, P): "kept", (2, P): "kept", (3, P): "blanked", (4, P): "blanked"})

    @check("G11 C6-24 / C6-11: the shared-event check reads the interpreted date (a 2023 filing's entitlement entered 2028-07-10, interpreted 2018-07-10, shares the event of its 2018 twin: one house entered twice; with the entered date the stage dates differ and the pair stays two units)")
    def _():
        kw = dict(trk="TPM 2018-201", addr="2234 CALIFORNIA ST", apn="336-291-01", proj="California Home", juris="PLACENTIA")
        rows = [mk(1, 2023, ent=("2018-07-10", 1), **kw), mk(2, 2023, ten="Renter", ent=("2028-07-10", 1), **kw)]  # tenure differs: two units unless C6-11 (b) reads one house
        fix = {"JURIS_NAME": "PLACENTIA", "CNTY_NAME": "Test", "YEAR": "2023", "APN": "336-291-01", "STREET_ADDRESS": "2234 CALIFORNIA ST", "JURS_TRACKING_ID": "TPM 2018-201",
               "PROJECT_NAME": "California Home", "UNIT_CAT": "SFD", "TENURE": "Renter", "stage": "entitlement", "date_as_entered": "2028-07-10", "interpreted_date": "2018-07-10", "reason": "2 for 1"}
        R = ref.run(rows, ref.Disambiguation(()), (fix,), "off")
        return all_ok([expect("verdict", R.rel[(1, 2)].verdict, "SAME"),
                       expect("the entitlement counts once", {k: v for k, v in cell_outs(R).items() if k[1] == E}, {(1, E): "relocated:2018", (2, E): "blanked"})])

    return CHECKS
