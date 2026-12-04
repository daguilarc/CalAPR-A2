"""T0e anchors: bounds on the cleaned CSV's units per (date year, stage), computed from tablea2.csv alone.

Reader: Diego, who publishes the cleaned CSV. He loses correct year totals if a wrong engine (one that never
relocates stages, or one that drops rows) passes checks that read the engine's own output. These anchors read
only the raw file (csv.reader) and the rulings in openspec/changes/archive/2026-11-25-stage-level-cleaning/2026-11-25-stage-level-cleaning-openspec.md.
Standard library only. It imports no cleaner, engine or identity module.

Quantities, per (date year y in 2018-2025, stage s):
  UB(y, s)         units of every active cell with date year y, no deduplication, plus (JUDGMENT J-A9) the units of
                   every positive-count cell with no readable date, counted in its row's filing YEAR (y = YEAR).
  LB_in(y, s)      units of in-year cells (date year == filing YEAR) over distinct records.
  LB_certain(y, s) units of certain cells (see _certain).
  S_R, S_Y         certain cells whose filing year differs from / equals the date year.
  LB_rows          distinct records holding at least one in-year in-window cell.
"""
import csv
import hashlib
import re
from collections import Counter, defaultdict

csv.field_size_limit(10**9)

YEARS = tuple(range(2018, 2026))  # R5, ruled by Diego (VALID_YEARS), recorded in the openspec rulings table
STAGES = (  # (stage, date column, count column), openspec "Pipeline map"
    ("entitlement", "ENT_APPROVE_DT1", "NO_ENTITLEMENTS"),
    ("permit", "BP_ISSUE_DT1", "NO_BUILDING_PERMITS"),
    ("completion", "CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS"),
)
STAGE_NAMES = tuple(s[0] for s in STAGES)
PAIRS = tuple((y, s) for y in YEARS for s in STAGE_NAMES)
# R-1 (Diego): HCD's geocoder columns are ignored when two records are compared.
GEOCODER_COLS = ("LATITUDE", "LONGITUDE", "STD_ADDRESS", "SCORE")
# Identity fields of a cell (T0e: the S_R / S_Y match fields), in the order the proposal lists them.
# JUDGMENT J-A8 (t0f fix): the identity function treats PROJECT_NAME and NOTES as evidence, never as a conflict
# (openspec "Identity function": "A PROJECT_NAME that holds a permit id supplies it as equality evidence only"; R-2
# merges "the same unit"). T0f's reference merged one (2021, completion) unit across rows that differ in PROJECT_NAME and
# one date (Anaheim 03731004/03731005, A-TOWN 23212136), so the R-2 groups ignore these two columns.
R2_IGNORED_COLS = ("PROJECT_NAME", "NOTES")
CELL_ID_COLS = ("JURIS_NAME", "CNTY_NAME", "STREET_ADDRESS", "APN", "JURS_TRACKING_ID",
                "PROJECT_NAME", "UNIT_CAT", "TENURE")

# JUDGMENT J-A1 (openspec "Identity function" item 1, tracking-id placeholders; recorded 2026-11-25): a tracking
# id equal to one of these after removing punctuation, or with no digit, is missing information.
MISSING_ID_TOKENS = frozenset({"NA", "NONE", "NULL", "SFR", "ADU", "99999", "0"})
# JUDGMENT J-A2 (same item): an APN of all nines (10+ digits) is missing.
# JUDGMENT J-A3 (same item, and the "Conventions" paragraph): a street address with no digit, or whose number is a
# placeholder (999999 SEE DESCRIPTION), is "no usable street address".
# JUDGMENT J-A10 (T2b P1–P2, Diego 2026-11-27, comparison detail revised 2026-11-28): the engine accepts
# no-digit intersections and normalizes suffixes and directions. The independent anchors keep J-A3 and J-A7
# for token construction. T10 must check the resulting bounds against the engine after these rules land.
# JUDGMENT J-A4 (this task, narrower than the openspec): the Excel-damage shapes of item 1 are NOT treated as
# missing here. Treating fewer values as missing makes fewer identical rows count one per row, which can only
# lower LB_in, so the bound stays valid for an engine that treats them as missing.
_ISO_DATE = re.compile(r"^(\d{4})-\d{2}-\d{2}$")  # tablea2.csv holds only blank or this shape (survey, t0e/survey.out)
_RANGE = re.compile(r"^\s*\d+[A-Z]?\s*(?:-|&|/|\bAND\b|\bTO\b)\s*\d+", re.I)
_PLACEHOLDER_NUMBER = re.compile(r"^\s*9{5,}\b")
_ID_SPLIT = re.compile(r"[;/&:|\n]|\bAND\b|(?<!\d),|,(?!\d{3}\b)")  # openspec item 2: split set, comma outside 1,234
_NONALNUM = re.compile(r"[^A-Z0-9]")


def date_year(value):
    """Year of a readable date (ISO yyyy-mm-dd), else None."""
    m = _ISO_DATE.match(value or "")
    return int(m.group(1)) if m else None


def count_of(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _compact(value):
    return _NONALNUM.sub("", (value or "").upper())


def _zero_stripped(compact):
    return re.sub(r"\d+", lambda m: m.group().lstrip("0") or "0", compact)


def _year_variant(token):
    """openspec item 2: the first numeric run is a year when a separator and a further run follow it and its
    value is 2-digit 18-25 or 4-digit 2018-2025; returns the token with that run written as 4 digits."""
    m = re.search(r"\d+", token)
    if not m or not re.match(r"[^0-9A-Z]+\d", token[m.end():]):
        return None
    run = m.group()
    if len(run) == 2 and 18 <= int(run) <= 25:
        run = "20" + run
    elif not (len(run) == 4 and 2018 <= int(run) <= 2025):
        return None
    return token[:m.start()] + run + token[m.end():]


def permit_tokens(value):
    """Normalized permit tokens of a tracking id. Superset of variants (raw-compact, zero-stripped, year-written
    as 4 digits): extra variants only make more records share a token, which excludes more cells from
    LB_certain and keeps it a lower bound."""
    out = set()
    for part in _ID_SPLIT.split((value or "").upper()):
        part = part.strip()
        if not any(ch.isdigit() for ch in part):
            continue
        base = _compact(part)
        if base in MISSING_ID_TOKENS:
            continue
        forms = {base}
        yv = _year_variant(part)
        if yv:
            forms.add(_compact(yv))
        # JUDGMENT J-A5 (t0f fix): a leading alphabetic prefix (SPC/AR 2023-013, BS1902103) is not part of the permit
        # number a jurisdiction writes elsewhere (2023-013); the prefix-stripped number is a further form when it has
        # at least 5 characters. More forms only make more records share a token (fewer certain cells).
        bare = re.sub(r"^[A-Z][A-Z .\-]*?(?=\d)", "", part)
        if bare != part and len(_compact(bare)) >= 5:
            forms.add(_compact(bare))
            yv2 = _year_variant(bare)
            if yv2:
                forms.add(_compact(yv2))
        for f in list(forms):
            forms.add(_zero_stripped(f))
        out |= {f for f in forms if f}
    return out


def project_permit_tokens(value):
    """JUDGMENT J-A6 (t0f fix): a permit id held in PROJECT_NAME. Every whitespace-separated word of the project name
    that holds a digit and has at least 5 alphanumeric characters is read as a tracking id (permit_tokens)."""
    out = set()
    for w in (value or "").split():
        if len(_compact(w)) >= 5:
            out |= permit_tokens(w)
    return out


def apn_token(value):
    digits = re.sub(r"\D", "", value or "")
    if not digits or (len(digits) >= 10 and set(digits) == {"9"}):
        return None
    return digits.lstrip("0") or None


def address_missing(value):
    v = value or ""
    return (not any(ch.isdigit() for ch in v)) or bool(_PLACEHOLDER_NUMBER.match(v))


def address_token(value):
    return None if address_missing(value) else (_compact(value) or None)


# JUDGMENT J-A7 (t0f fix): street suffix, compass and unit words are written in variants (Rd/Road, St/Street, W/West,
# "1/2 #A", "St A") that an identity function may equate or may not. Every one of them is dropped in the normalized
# forms, so two addresses differing only in these words share a token.
_SUFFIX_WORDS = frozenset("""ALLEY ALY AVENUE AVE AV BOULEVARD BLVD CIRCLE CIR COURT CT COVE CV CROSSING XING DRIVE DR
EXPRESSWAY EXPY FREEWAY FWY HEIGHTS HTS HIGHWAY HWY LANE LN LOOP PARKWAY PKWY PATH PIKE PLACE PL PLAZA PLZ POINT PT
ROAD RD ROW RUN SQUARE SQ STREET ST TERRACE TER TRACE TRAIL TRL WALK WAY""".split())
_COMPASS_WORDS = frozenset("""N S E W NE NW SE SW NORTH SOUTH EAST WEST NORTHEAST NORTHWEST SOUTHEAST SOUTHWEST""".split())
_UNIT_WORDS = frozenset("APT APARTMENT UNIT STE SUITE SPC SPACE BLDG BUILDING LOT NO".split())
_FRACTION = re.compile(r"^\d+/\d+$")


def _address_form(part, strip_unit):
    words = re.findall(r"[A-Z0-9/]+", part)
    if strip_unit:
        cut = next((i for i, w in enumerate(words) if i > 0 and w in _UNIT_WORDS), len(words))
        words = [w for w in words[:cut] if not _FRACTION.match(w)]
    words = [w for w in words if w not in _SUFFIX_WORDS and w not in _COMPASS_WORDS]
    if strip_unit and len(words) > 2 and len(words[-1]) <= 2 and not words[-1].isdigit():
        words = words[:-1]  # trailing unit letter ("1525 Coronel St A")
    form = _compact(" ".join(words))
    return form if any(ch.isdigit() for ch in form) else None


def address_tokens(value):
    """Token set of a street address: compact form, plus the suffix/compass-free form and the further unit-free
    form of each line (lines split on newline and ';'; text after the first comma is a unit part)."""
    if address_missing(value):
        return set()
    out = set()
    for line in re.split(r"[\n;]", (value or "").upper()):
        if not any(ch.isdigit() for ch in line):
            continue
        out.add(_compact(line))
        out.add(_address_form(line, False))
        out.add(_address_form(line.split(",")[0], True))
    out.discard(None)
    out.discard("")
    return out


_ORDINAL_LED = re.compile(r"^\s*\d+(?:ST|ND|RD|TH)\b")


def _house_number_address(value):
    """A street address that starts with a house number (not an ordinal street such as `5TH ST`)."""
    v = (value or "").upper()
    return bool(re.match(r"^\s*\d", v)) and not _ORDINAL_LED.match(v)


def address_is_range(value):
    return bool(_RANGE.match(value or ""))


def project_token(value):
    c = _compact(value)
    return None if (not c or c in ("NA", "NONE", "NULL")) else c


def permit_missing(value):
    return not permit_tokens(value)


def record_tokens(row, ix):
    """The token set of a record (T0e: permit tokens, APN digits, street-address tokens, PROJECT_NAME compact and its permit-shaped words).
    One namespace: a PROJECT_NAME equal to an address, or an APN equal to a permit number, counts as shared."""
    toks = set(permit_tokens(row[ix["JURS_TRACKING_ID"]]))
    toks |= address_tokens(row[ix["STREET_ADDRESS"]])
    toks |= project_permit_tokens(row[ix["PROJECT_NAME"]])
    for t in (apn_token(row[ix["APN"]]), project_token(row[ix["PROJECT_NAME"]])):
        if t:
            toks.add(t)
    return toks


def _h8(text):
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big")


def _h16(text):
    return hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()


def id_value(value):
    """T7-7: the export's NULL marker reads as blank. Same comparison as NULL_TOKEN in
    data-cleanup/tablea2_parsefilter_repair.py (`v == NULL_TOKEN`: exact token, no strip). Used for the cell key only."""
    return "" if value == "NULL" else value


def cell_key(row, ix, stage, date, count, year):
    """Identity of a cell for the S_R / S_Y membership test. `year` is the date year on the anchor side and the
    output's own YEAR column on the comparator side, so a match demands YEAR == date year."""
    return _h16("\x1f".join([id_value(row[ix[c]]) for c in CELL_ID_COLS] + [stage, date, str(count), str(year)]))


def active_cells(row, ix):
    """(stage, date, count, date_year) for every active cell: positive integer count and a readable date."""
    for stage, dcol, ccol in STAGES:
        k = count_of(row[ix[ccol]])
        dy = date_year(row[ix[dcol]])
        if k > 0 and dy is not None:
            yield stage, row[ix[dcol]], k, dy


def read_records(path):
    f = open(path, newline="", encoding="utf-8")
    r = csv.reader(f)
    header = next(r)
    return f, header, {c: i for i, c in enumerate(header)}, r


def _hamming1(a, b):
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1


class Anchors:
    def __init__(self):
        self.UB = Counter()
        self.LB_in = Counter()
        self.LB_certain = Counter()
        self.S_R = Counter()
        self.S_Y = Counter()
        self.S_R_cells = 0
        self.S_Y_cells = 0
        self.required_keys = {}  # cell key -> "S_R" | "S_Y"
        self.LB_rows = 0
        self.records = 0
        self.d1t_pairs = 0
        self.d1t_cap = Counter()  # (year, stage) -> units of the copies in same-filing one-character date pairs
        self.r2_groups = 0  # same-filing groups equal in every non-geocoder column but one stage date (>= 2 dates)
        self.r2_rows_cap = 0  # rows an R-2 merge can remove: sum over those groups of (rows - 1)
        self.r2_cap = Counter()  # (date year, stage) -> units at every date of those groups (R-2 add-back cap)
        self.c611_groups = 0  # C6-11 groups: same filing, same compact house-number address, UNIT_CAT and permit-token set, one count-1 stage event
        self.c611_cap = Counter()  # (date year, stage) -> units of the cells of those groups (C6-11 add-back cap)


def compute_anchors(path, ignore_geocoder=True):
    """Two passes over `path` with csv.reader. Pass 1 counts, per (jurisdiction, county, token), the records
    holding the token. Pass 2 builds every anchor.
    ignore_geocoder=False keys distinct records on all 69 columns (the key before R-1); it exists only to identify
    which quantity reproduces the figures of before_code_audit_r2/attack/q2.out (t0e/t0e4.py)."""
    f, header, ix, rows = read_records(path)
    tok_count = Counter()
    for row in rows:
        jc = row[ix["JURIS_NAME"]].strip().upper() + "\x1f" + row[ix["CNTY_NAME"]].strip().upper()
        for t in record_tokens(row, ix):
            tok_count[_h8(jc + "\x1f" + t)] += 1
    f.close()

    a = Anchors()
    seen = set()
    d1t_groups = defaultdict(lambda: defaultdict(int))  # (juris+county, filing, address, stage, count) -> {date: units}
    skip = GEOCODER_COLS if ignore_geocoder else ()
    non_geo = [i for i, c in enumerate(header) if c not in skip]
    f, header, ix, rows = read_records(path)
    date_ix = {stage: ix[dcol] for stage, dcol, _ in STAGES}
    r2_ix = [i for i in non_geo if header[i] not in R2_IGNORED_COLS]
    c611 = defaultdict(lambda: [0, 0])  # (jc, filing, address, UNIT_CAT, permit tokens, stage, date) -> [records, units] (count-1 cells)
    r2_groups = {}  # h8(stage + the r2_ix columns but that date) -> [rows, {date: units} of the differing stage, stage, {(date year, stage): units of every in-window cell of the rows}]
    for row in rows:
        a.records += 1
        filing = count_of(row[ix["YEAR"]])
        cells = list(active_cells(row, ix))
        # JUDGMENT J-A9 (ruled by Diego, recorded 2026-11-26): a positive-count cell with no readable date counts in
        # its row's filing year. Only UB takes these units; LB_in, LB_certain and the R-2 / d1t caps never see them.
        if filing in YEARS:
            for stage, dcol, ccol in STAGES:
                if count_of(row[ix[ccol]]) > 0 and date_year(row[ix[dcol]]) is None:
                    a.UB[(filing, stage)] += count_of(row[ix[ccol]])
        jc = row[ix["JURIS_NAME"]].strip().upper() + "\x1f" + row[ix["CNTY_NAME"]].strip().upper()
        toks = record_tokens(row, ix)
        certain_rec = (bool(toks) and not address_is_range(row[ix["STREET_ADDRESS"]])
                       and all(tok_count[_h8(jc + "\x1f" + t)] == 1 for t in toks))
        # distinct-record test (R-1/R3): a record with no permit and no street address counts each time
        if permit_missing(row[ix["JURS_TRACKING_ID"]]) and address_missing(row[ix["STREET_ADDRESS"]]):
            first_copy = True
        else:
            rid = _h16("\x1f".join(row[i] for i in non_geo))
            first_copy = rid not in seen
            seen.add(rid)
        row_has_inyear = False
        addr = address_token(row[ix["STREET_ADDRESS"]])
        row_cells = [((dy, st), k) for st, _, k, dy in cells if dy in YEARS]
        for stage, date, k, dy in cells:
            di = date_ix[stage]
            g = r2_groups.setdefault(_h8(stage + "\x1f" + "\x1f".join("" if i == di else row[i] for i in r2_ix)),
                                     [0, {}, stage, {}])
            g[0] += 1
            g[1][date] = g[1].get(date, 0) + k
            for pair, units in row_cells:  # a merged-away row loses every cell it holds, not only the differing stage
                g[3][pair] = g[3].get(pair, 0) + units
            inwin = dy in YEARS
            if inwin:
                a.UB[(dy, stage)] += k
            if inwin and dy == filing:
                row_has_inyear = True
                if first_copy:
                    a.LB_in[(dy, stage)] += k
            if inwin and certain_rec:
                a.LB_certain[(dy, stage)] += k
                kind = "S_Y" if dy == filing else "S_R"
                (a.S_Y if kind == "S_Y" else a.S_R)[(dy, stage)] += k
                if kind == "S_Y":
                    a.S_Y_cells += 1
                else:
                    a.S_R_cells += 1
                a.required_keys[cell_key(row, ix, stage, date, k, dy)] = kind
            if addr:
                d1t_groups[(jc, filing, addr, stage, k)][date] += k
                if k == 1 and inwin and _house_number_address(row[ix["STREET_ADDRESS"]]) and not address_is_range(row[ix["STREET_ADDRESS"]]):
                    ptoks = frozenset(permit_tokens(row[ix["JURS_TRACKING_ID"]]))
                    if ptoks:
                        g11 = c611[(jc, filing, addr, row[ix["UNIT_CAT"]].strip().upper(), ptoks, stage, date)]
                        g11[0] += 1
                        g11[1] += k
        if row_has_inyear and first_copy:
            a.LB_rows += 1
    f.close()

    a.d1t_cap, a.d1t_pairs = _d1t_pairs(d1t_groups)
    a.r2_cap, a.r2_groups, a.r2_rows_cap = _r2_groups(r2_groups)
    # C6-11 add-back cap: records of one filing that name one house (same compact address with a house number), one UNIT_CAT and
    # one non-empty permit-token set, and share a count-1 stage event (same stage and date), can be merged into one unit.  The
    # permit-token sets are not stripped of project numbers (the anchors have no census), which only enlarges a cap.
    for (jc, filing, addr, cat, ptoks, stage, date), (n, units) in c611.items():
        dy = date_year(date)
        if n >= 2 and dy in YEARS:
            a.c611_groups += 1
            a.c611_cap[(dy, stage)] += units
    return a


def _d1t_pairs(groups):
    """Same-filing one-character date pairs: two cells in one filing, same jurisdiction and county, same compact
    street address, same stage and same count, whose dates differ in exactly one character. Returns (cap, pairs).
    The cap adds, for every pair, the units at each of its two dates to that date's year, so it is the most a
    d1t add-back can reach at (date year, stage)."""
    cap = Counter()
    pairs = 0
    for (jc, filing, addr, stage, k), dates in groups.items():
        if len(dates) < 2:
            continue
        ds = sorted(dates)
        for i in range(len(ds)):
            for j in range(i + 1, len(ds)):
                if _hamming1(ds[i], ds[j]):
                    pairs += 1
                    for d in (ds[i], ds[j]):
                        dy = date_year(d)
                        if dy in YEARS:
                            cap[(dy, stage)] += dates[d]
    return cap, pairs


def _r2_groups(groups):
    """R-2 groups: rows of one filing equal in every non-geocoder column (but PROJECT_NAME and NOTES) except one stage date, holding two or more
    distinct readable dates (any distance apart, so d1t pairs are a subset). Returns (cap, group count, row cap).
    The cap adds, for every group, the units of every in-window cell of its rows (all three stages: a merged-away row
    loses every cell it holds, and LB_in counted each of them): the most an R-2 merge can take out of (date year, stage).
    The row cap is rows - 1 per group: the most rows a merge can remove."""
    cap = Counter()
    n = rows_cap = 0
    for nrows, dates, stage, cell_units in groups.values():
        if len(dates) < 2:
            continue
        n += 1
        rows_cap += nrows - 1
        cap.update(cell_units)
    return cap, n, rows_cap


def ordering_failures(a):
    """T0e-1: UB >= LB_in >= LB_certain for every pair. Returns the failing (pair, relation) list."""
    bad = []
    for p in PAIRS:
        if not a.UB[p] >= a.LB_in[p]:
            bad.append((p, "UB<LB_in", a.UB[p], a.LB_in[p]))
        if not a.LB_in[p] >= a.LB_certain[p]:
            bad.append((p, "LB_in<LB_certain", a.LB_in[p], a.LB_certain[p]))
    return bad
