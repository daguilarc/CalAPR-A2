"""Independent reference implementation of the stage-level cleaning rules (task T0f).

Written from the rule text of openspec/changes/archive/2026-11-25-stage-level-cleaning/2026-11-25-stage-level-cleaning-openspec.md alone (rulings
table, conventions, identity function, P2b/P5/P6/P7 rule tables).  It imports only the standard
library and none of the cleaner's modules.  Its single product is, per stage cell and per row, an
outcome class (see `write_outcomes`), so a second implementation can be compared cell by cell.

Where the rule text is silent or ambiguous this module does NOT pick an answer.  Cells whose
outcome depends on such a gap get the outcome `undetermined:<GAP_ID>`; the gap ids are the keys of
`GAPS` (openspec Revisions 15 and 16 decided the five gaps of the first run; the registry holds what
is still open).  Totals report counted units and undetermined units separately.  Every judgment input is a
named definition with a comment saying who ruled it, or that it is a reading of the rule text
(`READING_*`).

Cell: one active stage of one record (positive integer count and a readable date).
Outcome classes for a cell: kept, blanked, relocated:<year>, deduplicated, removed, flagged:<token>,
undetermined:<GAP_ID>.  Row outcomes (stage column empty): kept, deduplicated, removed,
flagged:<token>, undetermined:<GAP_ID>.
"""
import argparse
import collections
import csv
import datetime
import fractions
import json
import os
import re
import sys

# --------------------------------------------------------------------------------------------
# Constants and named judgments
# --------------------------------------------------------------------------------------------

# R5 (Diego): valid years 2018-2025.
VALID_YEARS = tuple(range(2018, 2026))

# R-1 (Diego): HCD's geocoder columns are ignored when rows are compared for identity.
IDENTITY_IGNORED_COLUMNS = ("LATITUDE", "LONGITUDE", "STD_ADDRESS", "SCORE")

# Stage -> (date column, count column).  Openspec "Pipeline map": entitlement, permit, completion.
STAGES = (
    ("entitlement", "ENT_APPROVE_DT1", "NO_ENTITLEMENTS"),
    ("permit", "BP_ISSUE_DT1", "NO_BUILDING_PERMITS"),
    ("completion", "CO_ISSUE_DT1", "NO_OTHER_FORMS_OF_READINESS"),
)
STAGE_COLS = {s: (d, c) for s, d, c in STAGES}
DATE_COLS = tuple(d for _, d, _ in STAGES)
STAGE_CODES = {"ENT": "entitlement", "BP": "permit", "CO": "completion"}  # openspec, disambiguation file

# Gap registry: id -> (what the rule text leaves open, the case that exposes it).
GAPS = {
    "G_COPY_MULTIPLE_INTACT": (
        "Copies row: a row identical to another except one missing or malformed field merges into "
        "'the intact row'. When two intact rows differ in that field the text names no row the copy "
        "belongs to.",
        "same filing: two rows equal except JURS_TRACKING_ID (B21-1, B21-2) and a third equal row with "
        "a blank JURS_TRACKING_ID",
    ),
}


class RuleGapError(Exception):
    pass


# --------------------------------------------------------------------------------------------
# Missing-information predicates (identity function item 1)
# --------------------------------------------------------------------------------------------

_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
_EXCEL_SCI = re.compile(r"\d[Ee]\+\d")
_EXCEL_MDY = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
_EXCEL_YMD = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# READING_DMON: "d-Mon" read as the whole value: 1-2 digits, hyphen, a month abbreviation.  The text
# says an id of shape NN-LLL-NNNN is not damage, so a full match is required.
_EXCEL_DMON = re.compile(r"^\d{1,2}-(%s)$" % "|".join(_MONTHS), re.I)
_MISSING_WORDS = {"NA", "NONE", "NULL"}
# Openspec item 1: tracking-id placeholders.
_TRACKING_PLACEHOLDERS = {"N/A", "SFR", "ADU", "NULL", "99999", "0", "NONE", "NA"}
_NO_DIGIT = re.compile(r"^\D*$")


def _squash(v):
    return re.sub(r"\s+", " ", (v or "").replace("\xa0", " ")).strip()


def _excel_damage(s, apn=False):
    if _EXCEL_SCI.search(s):
        return "sci"
    if apn and "/" in s:
        return "date"
    if _EXCEL_MDY.match(s) or _EXCEL_YMD.match(s) or _EXCEL_DMON.match(s):
        return "date"
    return ""


def tracking_missing(value):
    """Item 1 applied to a whole tracking id."""
    s = _squash(value)
    if not s:
        return True
    up = s.upper()
    if re.sub(r"[^A-Z0-9]", "", up) in _MISSING_WORDS or up in _TRACKING_PLACEHOLDERS:
        return True
    if _NO_DIGIT.match(s):
        return True
    return bool(_excel_damage(s))


# --------------------------------------------------------------------------------------------
# Permit key (item 2)
# --------------------------------------------------------------------------------------------

_SPLIT_RE = re.compile(r"[;/&:|\n]|\bAND\b|(?<!\d),|,(?!\d{3}\b)", re.I)
_DESIGNATOR_ALONE = re.compile(r"^(LOT|UNIT|APT|SPACE|SP|SPC|STE|BLDG|#)\s*[-:.#]?\s*\d{1,3}$")
# READING_SHORT: "short number" read as 1-3 digits.
_PROJECT_ID_SHAPES = (
    re.compile(r"^[A-Z]{0,4}\d+(?:[-/]\d+)+$"),
    re.compile(r"^[A-Z]{1,4}\d{4,}$"),
)
# READING_PROJECT_ID: a PROJECT_NAME "holds a permit id" when one of its words has a permit-id shape
# (letters, digits and separators); the text gives no shape (gap listed in the report).


# J3 (Diego): "A letters-only prefix difference is not a different permit."  A prefix is a run of letters
# that is glued to the digits (`BFT20-0156`, `BP49946-18rev`) or joined to them by spaces, hyphens, dots or `#`
# (`BLDG-24386`, `ADUP #20-0131`).  Permit equality and the permit key (hence project numbers, R2a) ignore it.
_PREFIX = re.compile(r"^(?:[A-Z]+[\s\-#.]*)+(?=\d)")


def _unprefixed(s):
    return _PREFIX.sub("", s, count=1)


def _letters_only(word):
    core = re.sub(r"[^A-Z0-9]", "", word)
    return bool(core) and core.isalpha()


def _norm_runs(s):
    """Per-numeric-run zero stripping, the year rule, separators removed (item 2)."""
    runs = re.findall(r"\d+|[A-Z]+|[^A-Z0-9]+", s)
    first = next((i for i, r in enumerate(runs) if r.isdigit()), None)
    if (first is not None and first + 2 < len(runs) and not runs[first + 1][0].isalnum()
            and runs[first + 2].isdigit()):
        r = runs[first]
        if len(r) == 2 and 18 <= int(r) <= 25:
            runs[first] = "20" + r
        # a 4-digit run in 2018-2025 is already written as 4 digits
    out = []
    for r in runs:
        if r.isdigit():
            out.append(r.lstrip("0") or "0")
        elif r[0].isalpha():
            out.append(r)
    return "".join(out)


_TRAILING_WORD = re.compile(r"(?<=\d)[\s\-./#]+[A-Z]+$")


def _form_set(variants):
    forms = set()
    for v in variants:  # like with like (item 2): a separator-removed form never equals a zero-stripped one
        forms.add(("sep", re.sub(r"[^A-Z0-9]", "", v)))
        forms.add(("norm", _norm_runs(v)))
    forms.discard(("sep", ""))
    forms.discard(("norm", ""))
    return frozenset(forms)


def _forms(token):
    """-> (full, bare, prefix): the equality forms of one permit token, of the whole token and of the token without its letters-only
    prefix or words (J3), and the letters-only prefix.

    READING_FORMS: the text lists equality after separator removal, after zero stripping per numeric run, and drops letters-only
    words (J3).  `BCB1820580` = `BCB 1820580` (separator removal, I07-space) and `BP 49113-18` = `49113-18` (J3, I10) both hold in
    the fixture, so the forms of the whole token and of the token without its letters-only words are both compared.
    """
    words = token.split()  # letters-only words at either end drop (J3); one between two numbers stays part of the id (C6-13, any separator)
    while words and _letters_only(words[0]):
        words = words[1:]
    while words and _letters_only(words[-1]):
        words = words[:-1]
    kept = " ".join(words)
    variants = [token] + ([kept] if kept and kept != token else [])
    bare_variants = [_unprefixed(v) for v in variants]
    bare_variants += [_TRAILING_WORD.sub("", v) for v in variants + bare_variants]  # item 2: a trailing letters-only word drops (`2341-HDP`, `2019-5302-B`)
    m = _PREFIX.match(token)
    prefix = "".join(re.findall(r"[A-Z]+", m.group(0))) if m else ""
    full = _form_set([token])
    bare = _form_set(variants + [v for v in bare_variants if v not in variants])
    return full, bare, prefix


def _prefix_compatible(p, q):
    """J3 narrowed (Revision 116): a letters-only prefix difference is formatting when one side has no prefix, the prefixes differ by one
    letter (a missing, extra, different or swapped letter) or one contains the other (BFT/BF, SRP/SPR, BLDG-/bare); entirely different
    prefixes (RPPL/PRJ, PHCR/CBNR) are different series."""
    if not p or not q or p == q or p in q or q in p:
        return True
    if abs(len(p) - len(q)) > 1:
        return False
    if len(p) == len(q):
        diff = [k for k in range(len(p)) if p[k] != q[k]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and p[diff[0]] == q[diff[1]] and p[diff[1]] == q[diff[0]])
    short, long_ = sorted((p, q), key=len)
    return any(long_[:k] + long_[k + 1:] == short for k in range(len(long_)))


def _tok_equal(a, b):
    """Two tokens are equal when their full forms share one, or their bare forms do and the prefixes are compatible."""
    return bool(a["full"] & b["full"]) or (bool(a["bare"] & b["bare"]) and _prefix_compatible(a["prefix"], b["prefix"]))


# C6-13: a letters-only code inside a hyphenated id (`PDS2020-RESPRI-000289`) is part of the permit number; where ids that
# differ only in that code share an address in the jurisdiction (the census in `build_context`) it is a record-type label
# and drops for that jurisdiction.
_INNER_CODE = re.compile(r"^([A-Z0-9]+)-([A-Z]{2,})-([A-Z0-9][A-Z0-9\-]*)$")


def _make_token(text, source):
    key = _norm_runs(_unprefixed(text))  # J3: the key is the token's equality class, so project numbers follow it
    m = _INNER_CODE.match(text)
    code = (m.group(2), m.group(1) + "-" + m.group(3)) if m and re.search(r"\d", text) else None
    full, bare, prefix = _forms(text)
    return {"text": text, "key": key, "full": full, "bare": bare, "prefix": prefix, "forms": full | bare, "source": source, "code": code}


def _variants(t, ctx, juris):
    """The token, and its code-stripped reading where the census made the inner code a label (C6-13)."""
    if t["code"] and (juris, t["code"][0]) in ctx.drop_codes:
        return [t, _make_token(t["code"][1], t["source"])]
    return [t]


def token_forms(t, ctx, juris):
    """All forms of a token in its jurisdiction (for blocking and census buckets)."""
    return frozenset().union(*[v["forms"] for v in _variants(t, ctx, juris)])


def tok_equal(a, b, ctx, ja, jb):
    return any(_tok_equal(x, y) for x in _variants(a, ctx, ja) for y in _variants(b, ctx, jb))


def _matching_pn(t, pn, ctx, j):
    """The project-number tokens of `pn` (an index form -> tokens) that token `t` equals."""
    seen = []
    for f in token_forms(t, ctx, j):
        for q in pn.get(f, ()):
            if q not in seen and tok_equal(t, q, ctx, j, j):
                seen.append(q)
    return seen


def _id_like(word):
    """Convention 19: letters with 4 or more digits, or a hyphenated id."""
    return bool((re.search(r"[A-Z]", word) and len(re.findall(r"\d", word)) >= 4)
                or (re.search(r"\d", word) and re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", word)))


def _split_ids(value):
    """Item 2 split characters (a newline always splits), then (convention 19) a space only between two id-like words."""
    out = []
    for piece in _SPLIT_RE.split(value.upper()):
        cur = []
        for w in piece.split():
            if cur and _id_like(cur[-1]) and _id_like(w):
                out.append(" ".join(cur))
                cur = []
            cur.append(w)
        if cur:
            out.append(" ".join(cur))
    return out


def permit_tokens(value):
    """Item 2 on one tracking id; returns tokens (dicts) in order. Missing values give []."""
    if tracking_missing(value):
        return []
    out = []
    for raw in _split_ids(value):
        t = _squash(raw).upper()
        if not t or not re.search(r"\d", t):
            continue
        if _DESIGNATOR_ALONE.match(t):
            continue
        if t in _TRACKING_PLACEHOLDERS:  # READING_TOKEN_PLACEHOLDER: placeholders apply per token too
            continue
        if _excel_damage(t):
            continue
        out.append(_make_token(t, "tracking"))
    return out


def project_tokens(value):
    """Permit ids held by a PROJECT_NAME: equality evidence only.  C6-14: a word with letters and at least 3 digits is a
    permit id; a digits-only word (`1-4`, `3-8`) and a zoning district code (`R-2`, `MU-2`, `R-13`) are not."""
    out = []
    for w in _squash(value).upper().split():
        w = w.strip(".,;:()")
        if re.search(r"[A-Z]", w) and len(re.findall(r"\d", w)) >= 3:
            out.append(_make_token(w, "project"))
    return out


# --------------------------------------------------------------------------------------------
# Parcel relation (item 4)
# --------------------------------------------------------------------------------------------

_APN_DESIGNATOR = re.compile(r"LOT|UNIT|TRACT|TBD")


def _apn_state(value):
    """-> (state, digits): state in missing / unknown / ok."""
    s = _squash(value).upper()
    if not s:
        return "missing", ""
    if s == "9999999999" or re.sub(r"[^A-Z0-9]", "", s) in _MISSING_WORDS:  # item 1: `N/A`, `NONE`, `NULL` in any case or punctuation
        return "missing", ""
    d = _excel_damage(s, apn=True)
    if d in ("sci", "date"):  # item 6 (Diego, 2026-11-27): exponent-formatted APN text reads unknown
        return "unknown", ""
    if _NO_DIGIT.match(s):
        return "missing", ""
    digits = re.sub(r"\D", "", s)
    # Item 6 (Diego, 2026-11-27): validity is judged on the value as entered, with no length gate (`22197` and
    # `47287` are valid APNs).  An all-zero value (at least one digit, every digit 0) is missing.
    if not digits.strip("0"):
        return "missing", ""
    # Item 6: a designator word, a street word or a letter word beside other text in the field is damage (`TBDLOT4`,
    # `(lot 11)`, `Lot 20`, `915 HARVEST`, `Tract 3066`); prefixed and letter-suffixed parcels are valid
    # (`T0000023456`, `TP20132010000`, `363-570-11s`).
    tokens = s.split()
    if _APN_DESIGNATOR.search(s) or (len(tokens) > 1 and any(re.fullmatch(r"[^A-Z0-9]*[A-Z]{2,}[^A-Z0-9]*", w) for w in tokens)):
        return "unknown", ""
    return "ok", digits.lstrip("0")


def _apn_equal(a, b):
    """Item 4(A): digits equal after removing leading zeros; a `000` or `0000` suffix is tolerated."""
    return a == b or any(a == b + z or b == a + z for z in ("000", "0000"))


def parcel_relation(a_apn, a_prior, b_apn, b_prior):
    sa, da = _apn_state(a_apn)
    sb, db = _apn_state(b_apn)
    # C6-10 (C6 settlement): PRIOR_APN is a parcel value; the relation is equal when any usable value of one record
    # (APN or PRIOR_APN) matches any usable value of the other.
    va = [d for s_, d in (_apn_state(a_apn), _apn_state(a_prior)) if s_ == "ok"]
    vb = [d for s_, d in (_apn_state(b_apn), _apn_state(b_prior)) if s_ == "ok"]
    if any(_apn_equal(x, y) for x in va for y in vb):
        return "equal"
    if sa == "unknown" or sb == "unknown":
        return "unknown"
    if sa == "missing" or sb == "missing":
        return "missing"
    if _apn_equal(da, db):
        return "equal"
    # prior APN recognized: a side's APN equals the other side's prior APN
    for x, py in ((da, b_prior), (db, a_prior)):
        st, dy = _apn_state(py)
        if st == "ok" and _apn_equal(x, dy):
            return "equal"
    return "differs"


# --------------------------------------------------------------------------------------------
# Address relation (item 5)
# --------------------------------------------------------------------------------------------

# USPS street suffixes.  Words that are also common street-name words (Ridge, Valley, View, Point,
# Hill, Heights, Creek, Camino, Grove, Glen) are not treated as suffixes.
_SUFFIXES = {}
for _full, _abbr in (
    ("STREET", "ST"), ("AVENUE", "AVE"), ("AV", "AVE"), ("ROAD", "RD"), ("DRIVE", "DR"),
    ("BOULEVARD", "BLVD"), ("COURT", "CT"), ("LANE", "LN"), ("PLACE", "PL"), ("CIRCLE", "CIR"),
    ("TERRACE", "TER"), ("WAY", "WAY"), ("WY", "WAY"), ("HIGHWAY", "HWY"), ("PARKWAY", "PKWY"), ("LOOP", "LOOP"),
    ("TRAIL", "TRL"), ("SQUARE", "SQ"), ("ALLEY", "ALY"), ("CANYON", "CYN"), ("PLAZA", "PLZ"),
    ("CROSSING", "XING"), ("PATH", "PATH"), ("RUN", "RUN"), ("PASS", "PASS"), ("COVE", "CV"),
    ("MEWS", "MEWS"), ("ROW", "ROW"), ("SPUR", "SPUR"), ("WALK", "WALK"),
):
    _SUFFIXES[_full] = _abbr
    _SUFFIXES[_abbr] = _abbr

_DIRECTIONS = {
    "N": "N", "NORTH": "N", "S": "S", "SOUTH": "S", "E": "E", "EAST": "E", "W": "W", "WEST": "W",
    "NE": "NE", "NORTHEAST": "NE", "NW": "NW", "NORTHWEST": "NW", "SE": "SE", "SOUTHEAST": "SE",
    "SW": "SW", "SOUTHWEST": "SW",
}
_DESIG = {
    "APT": "UNIT", "APARTMENT": "UNIT", "UNIT": "UNIT", "#": "UNIT", "STE": "STE", "SUITE": "STE",
    "SP": "SPACE", "SPC": "SPACE", "SPACE": "SPACE", "BLDG": "BLDG", "BUILDING": "BLDG",
    "LOT": "LOT", "VILLA": "VILLA",
}
_ADDR_CACHE = {}


# A house number: digits, an optional one-letter suffix (a letter that starts no word: `12770Torch` is the number
# 12770 and the street TORCH, convention 3), and an optional fraction (convention 9: `5418 1/2` is its own number).
_HNUM = r"\d+(?:[A-Z](?![A-Z]))?(?:\s+\d+/\d+)?"


_HNUM_OR_FRACTION = r"(?:\d/\d|%s)" % _HNUM  # a bare fraction is `1/2`; `1496/1494` is two numbers of a list


def _num_token(t):
    m = re.match(r"^(\d+)([A-Z]?)(?:\s+(\d+/\d+))?$", t)
    return (m.group(1).lstrip("0") or "0") + m.group(2) + (" " + m.group(3) if m.group(3) else "") if m else t


def _num_value(token):
    """Numeric value of a house-number token (letter suffix ignored, a fraction added)."""
    m = re.match(r"^(\d+)[A-Z]?(?:\s+(\d+)/(\d+))?$", token)
    frac = fractions.Fraction(int(m.group(2)), int(m.group(3))) if m.group(2) and int(m.group(3)) else 0
    return int(m.group(1)) + frac


def parse_address(raw, mh=False):
    """-> dict(nums, core, suffix, unit) or None when no usable street address (missing, 'm').  `mh`: a mobile-home record
    (convention 22)."""
    if (raw, mh) in _ADDR_CACHE:
        return _ADDR_CACHE[(raw, mh)]
    res = _parse_address(raw, mh)
    _ADDR_CACHE[(raw, mh)] = res
    return res


def _is_mh(row):
    return _squash(row.get("UNIT_CAT", "")).upper() == "MH"


def row_address(row):
    """The record's address text.  Convention 23: when STREET_ADDRESS is missing and PROJECT_NAME holds a house number and a street
    with a suffix, that text is the address."""
    sa = row.get("STREET_ADDRESS", "") or ""
    if parse_address(sa) is None:
        pn = row.get("PROJECT_NAME", "") or ""
        p = parse_address(pn)
        if p is not None and p["nums"][0] != "@" and p["suffix"]:
            return pn
    return sa


def row_parsed(row):
    """The record's parsed address (conventions 22 and 23 applied)."""
    return parse_address(row_address(row), _is_mh(row))


# Intersections (convention 1) and streets with no house number (items 4 and 7).  A connector between two street names
# makes an intersection when the text holds at least two street-suffix words; a corner qualifier only locates it.  Two
# plain crossings are equal when they name the same two normalized streets in either order.  Text that conveys a relative
# position, holds more than two street parts, a unit designation or a comma-delimited locality compares as a full
# description, order and qualifiers kept.  A street with a suffix and no house number also compares as a full description.
_CONNECTOR = re.compile(r"\s+(?:AND|AT)\s+|\s*[&@]\s*|\s*/\s*")
_CORNER = re.compile(r"^(?:INTERSECTION OF|NEC|NWC|SEC|SWC|(?:N\s*/?\s*(?:EAST|WEST|E|W)|S\s*/?\s*(?:EAST|WEST|E|W)|NORTH(?:EAST|WEST)?|"
                     r"SOUTH(?:EAST|WEST)?|EAST|WEST|NE|NW|SE|SW|N|S|E|W)\s+CORNER)(?:\s+OF)?\s+")
_RELATIVE = re.compile(r"\b(?:OF|BETWEEN|NEAR|ADJACENT|ACROSS|BEHIND|OFF)\b")
_UNIT_WORD = re.compile(r"\b(?:UNIT|APT|APARTMENT|STE|SUITE|SPACE|SPC|SP|LOT|BLDG|BUILDING|VILLA)\b|#")
_LEADING_DIGIT = re.compile(r"^[(\-#\s]*\d")
_ORDINAL_LED = re.compile(r"^[(\-#\s]*\d+(?:ST|ND|RD|TH)\b")  # `5TH ST` is a numbered street, not house number 5


_LOCALITY_TAIL = re.compile(r"^(?:[A-Z .]+\s+)?(?:[A-Z]{2}\s+)?\d{5}(?:-\d{4})?$")  # `CA 93117`, `GOLETA CA 93117`


def _street_tokens(text):
    return tuple(_SUFFIXES.get(t, _DIRECTIONS.get(t, t)) for t in re.sub(r"[^A-Z0-9]", " ", text).split())


def _no_number_address(s):
    """-> parsed address for an intersection or a street without house number, else None (missing)."""
    suffix_words = [t for part in re.split(r"[,&@/]|\bAND\b|\bAT\b", s) for k, t in enumerate(re.sub(r"[^A-Z0-9 ]", " ", part).split())
                    if k >= 1 and t in _SUFFIXES]
    stripped = _CORNER.sub("", s, count=1)
    parts = [p for p in _CONNECTOR.split(stripped) if p.strip()]
    if _CONNECTOR.search(stripped) and len(suffix_words) >= 2:
        plain = (len(parts) == 2 and "," not in s and not _RELATIVE.search(stripped) and not _UNIT_WORD.search(stripped))
        core = ("X", tuple(sorted(_street_tokens(p) for p in parts))) if plain else ("DESC", _street_tokens(s))
        return {"nums": ("@",), "core": core, "suffix": "", "unit": (), "dir": (), "trail": ""}
    if _CONNECTOR.search(stripped):  # a connector with fewer than two suffix words stays missing
        return None
    # Identity item 1 (applied to addresses by history Revision 19(a)): a value with no digit is missing.  A zip or
    # city tail is not the street's digit, so `OCEAN MEADOWS LN, GOLETA, CA 93117` is missing; `5TH ST`, `HWY 173` and
    # `NEEDHAM AVENUE LOT 7` hold a digit and compare as a full description (the lot stays part of the text).
    if not any(re.search(r"\d", part) and not _LOCALITY_TAIL.match(part.strip()) for part in s.split(",")):
        return None
    first = re.sub(r"[^A-Z0-9 ]", " ", s).split()[:1]
    if suffix_words or (first and first[0] in ("HWY", "HIGHWAY")):
        return {"nums": ("@",), "core": ("DESC", _street_tokens(s)), "suffix": "", "unit": (), "dir": (), "trail": ""}
    return None


# Convention 5: a listed placeholder phrase makes the address missing whatever number precedes it.
_PLACEHOLDER_PHRASES = re.compile(r"\b(?:TO BE ASSIGNED|TBD|NOT ASSIGNED|NO ASSIGNED|NO ADDRESS|UNKNOWN|NONE ASSIGNED)\b")


def _scan_designators(toks):
    """-> (units, other tokens).  A unit is `(kind, identifier)`: a designator word (`UNIT`, `BLDG`, `LOT`, ...) and the token after it,
    or a `#x` token (kind `#`, which equals any kind: `Unit #B` = `#B`, `BLDG D` = `#D`, item 5).  Doubled words collapse and `#` glued to a
    word (`BLDG# F`, `#Lot 80`) is only its marker; of doubled designator words the last word that is not the `#` sign names the kind."""
    toks = [x for t in toks for x in ((t[:-1], "#") if t.endswith("#") and t[:-1] in _DESIG else (t,))]
    toks = [x for t in toks for x in (("#", t[1:]) if t.startswith("#") and t[1:] in _DESIG else (t,))]
    units, body = [], []
    i = 0
    while i < len(toks):
        t = toks[i].lstrip("-")
        if t.startswith("#") and len(t) > 1 and t.lstrip("#"):  # a doubled hash (`##401`) is the same designator
            units.append(("#", t.lstrip("#").lstrip("0") or "0"))
        elif t in _DESIG:
            j = i + 1
            while j < len(toks) and toks[j] in _DESIG:
                j += 1
            if j < len(toks):
                ident = toks[j][1:] if toks[j].startswith("#") and len(toks[j]) > 1 else toks[j]  # `APT #5`: the # is no part of it
                named = [w.lstrip("-") for w in toks[i:j] if w.lstrip("-") != "#"]
                units.append((_DESIG[named[-1]] if named else "#", ident.lstrip("0") or "0" if ident.isdigit() else ident))
                i = j
        else:
            body.append(t)
        i += 1
    return units, body


def _units_equal(ua, ub):
    """Designators are equal when the identifiers are and the kinds agree or one of them is `#`."""
    clean = lambda ident: re.sub(r"[^A-Z0-9]", "", ident) or ident  # (e) punctuation inside a designator drops
    sa, sb = sorted(ua, key=lambda u: clean(u[1])), sorted(ub, key=lambda u: clean(u[1]))
    return len(sa) == len(sb) and all(clean(x[1]) == clean(y[1]) and (x[0] == y[0] or "#" in (x[0], y[0])) for x, y in zip(sa, sb))


def _parse_address_list(s, mh=False):
    """An address list (`6263 N TOPANGA CANYON BLVD; 6263 N TOPANGA CANYON BLVD`): the street's own directional, core and
    suffix come from the first element (convention 13 reads the street's own directional, not those of the other addresses in
    the list), and so do its house numbers for the address relation (`7320-7322 N OSO AVE; 7320-7324 N OSO AVE` is
    `7320-7322 N OSO AVE`); `all_nums` collects the numbers of the elements on the same street for R7's range membership."""
    elems = [_parse_address(e, mh) for e in s.split(";") if e.strip()]
    if not elems or elems[0] is None:
        return None
    first = dict(elems[0])
    nums = list(first["nums"])
    for e in elems[1:]:
        if e is not None and e["core"] == first["core"] and e["suffix"] == first["suffix"]:
            nums.extend(n for n in e["nums"] if n not in nums)
    first["all_nums"] = tuple(nums)
    return first


# Convention 15: a parenthesized text is a designator only with a designator word (or `#`) and a number; `(Second Unit)` drops
_PAREN_DESIGNATOR = re.compile(r"(?:\b(?:UNIT|APT|APARTMENT|STE|SUITE|SPACE|SPC|SP|LOT|BLDG|BUILDING|VILLA)\b|#)\s*#?\s*[A-Z]?\d")


# Convention 25 (C7 settlement), address cleanup shapes.
_GLUED_HALF = re.compile(r"^(\s*\d{2,})1/2(?=[A-Za-z])(.*)$", re.S)  # (g) `8221/2STolandSt`
_CAMEL_BREAK = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STATE_ZIP_SEGMENT = re.compile(r"(?:[A-Z]{2})?\s*(?:\d{5}(?:-\d{4})?)?")  # (a) the last comma segment `CA`, `CA 95648`, `95648`


def _alt(words):
    return "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))


def _join_core(core):
    """(d) street names compare with internal spaces removed; an intersection or description core compares as it is."""
    return "".join(core) if all(isinstance(w, str) for w in core) else core


def _parse_address(raw, mh=False):
    half = _GLUED_HALF.match(raw)
    if half:  # (g) an Excel-glued `NNN1/2` reads `NNN 1/2`, and the camel-case words after it are split
        raw = half.group(1) + " 1/2 " + _CAMEL_BREAK.sub(" ", half.group(2))
    s = _squash(raw.replace("\n", " , ")).upper()
    # Convention 15: a parenthesized designator (`(LOT 11)`) is a designator; other parenthesized text drops.
    s = re.sub(r"\(([^)]*)\)", lambda m: " " + m.group(1) + " " if _PAREN_DESIGNATOR.search(m.group(1)) else " ", s)
    s = re.sub(r"[\[\]()]", "", s)  # (c) stray brackets and parentheses drop as periods do
    s = re.sub(r"\b([A-Z]+)\s*&\s*([A-Z])(?=\s*(?:,|$))", lambda m: m.group(1) + " # " + m.group(2) if m.group(1) in _SUFFIXES else m.group(0), s)  # (h) `ST & A`
    s = re.sub(r"[\u2019'`]", "", s)  # convention 14: apostrophes inside a name drop
    s = re.sub(r"\s*&\s*", "&", s)    # convention 14: spacing around `&` is normalized
    s = _squash(s)
    s = re.sub(r"^[^A-Za-z0-9]+(?=\d)", "", s)  # fix tasks 3 and 8: leading punctuation (`(`, `-`, `#`, `*`, `;`, a bullet) before the house number is stripped
    if not s or _PLACEHOLDER_PHRASES.search(s):
        return None
    s = re.sub(r"^(\d+[A-Z]?)\s+(%s)\s*,\s*(?=[A-Z]{2})" % _alt(_DIRECTIONS), r"\1 \2 ", s)  # (f) `14282 W, Monterey`
    s = re.sub(r"^(\d+[A-Z]?)\s+(%s)\s*,\s*([A-Z])(?=\s*(?:,|$))" % _alt(_SUFFIXES), r"\1 \2 \3", s)  # (i) `34633 Ave, H`
    if ";" in s:
        return _parse_address_list(s, mh)
    if _ORDINAL_LED.match(s) or not _LEADING_DIGIT.match(s):
        return _no_number_address(s)
    parts = [p.strip() for p in re.split(r",", s) if p.strip()]
    nums = []
    while len(parts) > 1 and re.fullmatch(r"\d+[A-Z]?", parts[0]) and re.match(r"^(&|AND\b)?\s*\d", parts[1]):
        nums.append(_num_token(parts.pop(0)))
    line = re.sub(r"^(&|AND\b)\s*", "", parts[0])
    # Convention 11: a single letter joined to the house number by a hyphen is a unit designator.
    hy = re.match(r"^(\d+)\s*-\s*([A-Z])(?![A-Z0-9])(.*)$", line)
    hyphen_unit = []
    if hy:
        hyphen_unit = [("UNIT", hy.group(2))]
        line = hy.group(1) + " " + hy.group(3)
    # Convention 24: a hyphen between the house number and the street is punctuation (`822 - OVERSTONE AVE`); a hyphen joining two numbers stays a range
    line = re.sub(r"^(\d+)\s*-\s*(?=[A-Z])", r"\1 ", line)
    m = re.match(r"^(%s)((?:\s*(?:[-&/]|AND)\s*%s)*)\s*(.*)$" % (_HNUM, _HNUM_OR_FRACTION), line)
    if not m:
        return None
    nums.append(_num_token(m.group(1)))
    for x in re.findall(_HNUM_OR_FRACTION, m.group(2)):
        if re.fullmatch(r"\d+/\d+", x):  # a bare fraction after a dash borrows the whole number: `315 1/2-1/4` is 315 1/2 and 315 1/4
            x = re.match(r"\d+", nums[-1]).group(0) + " " + x
        nums.append(_num_token(x))
    # READING_PLACEHOLDER_NUMBER: a house number of five or more nines is a placeholder
    if re.fullmatch(r"9{5,}", nums[0]):
        return None
    # Convention 17: an all-zero house number is a placeholder
    if re.fullmatch(r"0+", nums[0]):
        return None
    rest = m.group(3)
    units = list(hyphen_unit)
    # (b) a single letter right after the house number, glued or spaced, is the unit letter (`150 B Well Water Ln` = `150B Well Water Ln`);
    # N, S, E and W stay directionals, and a letter that is the whole street (`100 A ST`) stays a street
    glued = re.fullmatch(r"(\d+)([A-Z])", nums[-1]) if not m.group(2) else None
    spaced = rest.split()
    if glued and glued.group(2) not in _DIRECTIONS:
        nums[-1] = _num_token(glued.group(1))
        units.append(("#", glued.group(2)))
    elif spaced and re.fullmatch(r"[A-Z]", spaced[0]) and spaced[0] not in _DIRECTIONS and any(
            w not in _SUFFIXES and w not in _DIRECTIONS and w not in _DESIG for w in (x.replace(".", "") for x in spaced[1:])):  # periods drop (convention 14): `A Ln.`
        units.append(("#", spaced[0]))
        rest = " ".join(spaced[1:])
    found, body = _scan_designators(re.sub(r"[.]", "", rest).replace(":", " ").split())
    units += found
    for p in parts[1:]:
        pt = re.sub(r"[.]", "", p).replace(":", " ").split()
        if not pt:
            continue
        seg_units, _ = _scan_designators(pt)
        if seg_units:  # a designator word or a `#n` in a comma segment (`Unit #B`, `BLDG# F`, `BLD #2`)
            units += seg_units
        elif len(pt) == 1 and re.fullmatch(r"[A-Z]\d*|\d{1,3}[A-Z]?", pt[0]) and pt[0] not in _DIRECTIONS:
            units.append(("UNIT", pt[0]))
        # anything else is a city / state / zip tail
    # Convention 13: a directional is part of the street name, before or after it.
    # a street named by a direction (`NORTH ST`, `W NORTH ST`): the direction word next to the suffix is the name, not a directional
    sfx0 = next((k for k, w in enumerate(body) if w in _SUFFIXES), None)
    # `AVENUE 20`, `AVENUE K-10`: a suffix word followed by anything but a lone unit letter starts the street name
    numbered = sfx0 is not None and sfx0 + 1 < len(body) and not re.fullmatch(r"[A-Z]", body[sfx0 + 1])
    if sfx0 is not None and sfx0 >= 1 and not numbered and all(w in _DIRECTIONS for w in body[:sfx0]):
        body = body[:sfx0 - 1] + ["@" + _DIRECTIONS[body[sfx0 - 1]]] + body[sfx0:]
    elif sfx0 is None and body and all(w in _DIRECTIONS for w in body):  # `2 North`: a street named by a direction, no suffix
        body = body[:-1] + ["@" + _DIRECTIONS[body[-1]]]
    # Convention 20: a lone N, S, E or W after the last suffix word may be a unit letter (the census in `build_context` decides)
    sfx_last = max((k for k, w in enumerate(body) if w in _SUFFIXES and k >= 1), default=None)
    trail = body[sfx_last + 1] if (sfx_last is not None and len(body) == sfx_last + 2 and body[sfx_last + 1] in ("N", "S", "E", "W")) else ""
    dirs = tuple(sorted({_DIRECTIONS[t] for t in body if t in _DIRECTIONS}))
    kept = [t for t in body if t not in _DIRECTIONS]
    if kept:
        body = kept
    else:
        dirs = ()
    suffix = ""
    ltail = False  # (a) comma form ending in a state or zip segment with no suffix word: the core may end in the city
    stray = False  # words after the suffix that no rule reads (`RIVER RUN CICLE`: CICLE is a misspelled suffix, not a city)
    # Convention 16: a doubled suffix word reads once; the last suffix word is the street's suffix
    squeezed = []
    for w in body:
        if not (squeezed and w in _SUFFIXES and squeezed[-1] in _SUFFIXES and _SUFFIXES[w] == _SUFFIXES[squeezed[-1]]):
            squeezed.append(w)
    body = squeezed
    idx = next((k for k in range(len(body) - 1, 0, -1) if body[k] in _SUFFIXES), None)
    if idx is None:
        # Convention 22: on a mobile-home record a trailing number of 1 to 3 digits is the space designator, suffix word or not
        # a number right after HIGHWAY, HWY, ROUTE or SR is the route, part of the street name (`25849 HIGHWAY 74`)
        if mh and len(body) >= 2 and re.fullmatch(r"\d{1,3}", body[-1]) and body[-2] not in ("HIGHWAY", "HWY", "ROUTE", "RTE", "SR"):
            units.append(("UNIT", body[-1].lstrip("0") or "0"))
            body = body[:-1]
        if body and body[0] in _SUFFIXES:  # a suffix word first in the street (`AVENUE 20`) takes its standard form
            body = [_SUFFIXES[body[0]]] + body[1:]
        core = tuple(body)
        ltail = len(parts) >= 2 and bool(_STATE_ZIP_SEGMENT.fullmatch(parts[-1]))
    else:
        core = tuple(body[:idx])
        suffix = _SUFFIXES[body[idx]]
        tail = body[idx + 1:]
        # Convention 10 (amended): a trailing token equal to the house number plus one letter (`5800 TEHAMA AVE 5800A`) is that letter
        hn_unit = re.fullmatch(re.escape(nums[0].split()[0]) + r"([A-Z])", tail[0]) if tail else None
        if hn_unit and all(w.isalpha() or re.fullmatch(r"\d{5}(?:-\d{4})?", w) for w in tail[1:]):
            units.append(("UNIT", hn_unit.group(1)))
        # A letter range after the suffix (`2637 S GARTH AVE C - D`) is one designator `C-D`: C6-19 needs it to tell `C - D` from `A - B`
        elif len(tail) == 3 and tail[1] in ("-", "") and re.fullmatch(r"[A-Z]", tail[0]) and re.fullmatch(r"[A-Z]", tail[2]):
            units.append(("UNIT", tail[0] + "-" + tail[2]))
        # Conventions 10 and 18: a trailing bare unit number (at most 3 digits), alone or before a city / state / zip tail
        elif tail and re.fullmatch(r"[A-Z](?:&[A-Z])*|\d{1,3}[A-Z]?(?:&\d{1,3}[A-Z]?)*", tail[0]) \
                and all(w.isalpha() or re.fullmatch(r"\d{5}(?:-\d{4})?", w) for w in tail[1:]) \
                and (len(tail) == 1 or tail[0][0].isdigit() or (re.fullmatch(r"[A-Z]", tail[0]) and tail[0] not in _DIRECTIONS)):  # conv. 18: a letter before a locality tail
            units.append(("UNIT", tail[0]))
        stray = bool(tail) and not (hn_unit or (units and units[-1][1] in (tail[0], tail[0] + "-" + tail[-1])))
    if not core:
        return None
    return {"nums": tuple(nums), "core": core, "suffix": suffix, "unit": tuple(units), "dir": dirs, "trail": trail, "stray": stray, "ltail": ltail}


def _street_words(p):
    """The street's words in standard form (suffix words abbreviated), the suffix last; () for an intersection or description."""
    if p["core"] and p["core"][0] in ("X", "DESC"):
        return ()
    return tuple(_SUFFIXES.get(w, w) for w in p["core"]) + ((p["suffix"],) if p["suffix"] else ())


def _relation_of(pa, pb, ua, ub):
    """Relation of two parsed addresses with the unit designators `ua`, `ub` (C6-12 may take them from NOTES)."""
    pa, pb = dict(pa), dict(pb)  # the locality-tail reading below edits cores; the parse cache stays whole
    if sorted(pa["nums"]) != sorted(pb["nums"]):  # item 5: a list or range holds a set of numbers, whatever the order
        return "ne"
    # (a) a locality tail without a suffix word: when the other core is the front of this one, the rest is the city
    for long_, short in ((pa, pb), (pb, pa)):
        if (long_.get("ltail") and not long_["suffix"] and all(isinstance(w, str) for w in long_["core"] + short["core"])
                and len(long_["core"]) > len(short["core"]) and long_["core"][:len(short["core"])] == short["core"]):
            long_["core"] = short["core"]
            long_["ltail"] = False
    missing_suffix = False
    if _join_core(pa["core"]) != _join_core(pb["core"]):
        # Convention 16 (refined): one street's words equal the other's minus a trailing suffix word (`SILVER SPUR` / `SILVER SPUR WAY`,
        # `OLD TOPANGA CANYON` / `OLD TOPANGA CANYON RD`): the suffix is missing on one side
        wa, wb = _street_words(pa), _street_words(pb)
        if not (wa and wb and (_join_core(wa) == _join_core(wb[:-1]) and pb["suffix"] and not pa.get("stray") or _join_core(wb) == _join_core(wa[:-1]) and pa["suffix"] and not pb.get("stray"))):
            return "ne"
        missing_suffix = True
    elif pa["suffix"] and pb["suffix"] and pa["suffix"] != pb["suffix"]:
        return "ne"
    if pa["dir"] and pb["dir"] and pa["dir"] != pb["dir"]:  # convention 13: different directionals, different streets
        return "ne"
    if not _units_equal(ua, ub):
        return "umiss" if (not ua or not ub) else "unit_ne"
    return "eq" if (pa["suffix"] == pb["suffix"] and pa["dir"] == pb["dir"] and not missing_suffix) else "pre"


def address_relation(a, b):
    pa, pb = parse_address(a or ""), parse_address(b or "")
    if pa is None or pb is None:
        return "m"
    return _relation_of(pa, pb, pa["unit"], pb["unit"])


def _row_key(row):
    p = row_parsed(row)
    return None if p is None else (tuple(sorted(p["nums"])), _join_core(p["core"]))


def _address_key(raw):
    p = parse_address(raw or "")
    return None if p is None else (tuple(sorted(p["nums"])), _join_core(p["core"]))


# --------------------------------------------------------------------------------------------
# Disambiguation file (loader written from the openspec description)
# --------------------------------------------------------------------------------------------

_SIDE_FIELDS = ("filing_year", "street_address", "apn", "jurs_tracking_id", "project_name",
                "unit_cat", "tenure", "stage_date", "stage_count", "notes")
ONE_UNIT_VERDICTS = ("one_unit", "same_unit", "one_unit_concat_notes")


class Disambiguation:
    def __init__(self, entries=()):
        self.index = {}      # (juris, stage, side_a, side_b) -> verdict (both orientations)
        self.by_pair = {}    # (juris, stage, frozenset sides) -> entry
        self.count = 0
        for e in entries:
            self.add(e)

    @staticmethod
    def _side(d):
        return tuple(str(d.get(k, "")) for k in _SIDE_FIELDS)

    def add(self, e):
        stage = STAGE_CODES.get(e["stage"], e["stage"])
        a, b = self._side(e["case"]), self._side(e["partner"])
        key = (e["juris"], stage, frozenset((a, b)))
        prev = self.by_pair.get(key)
        if prev is not None:
            if prev["verdict"] != e["verdict"]:
                raise ValueError("contradictory entries for the same sides: %r and %r"
                                 % ((prev["juris"], prev["stage"], prev["verdict"]),
                                    (e["juris"], e["stage"], e["verdict"])))
            return
        self.by_pair[key] = e
        self.index[(e["juris"], stage, a, b)] = e["verdict"]
        self.index[(e["juris"], stage, b, a)] = e["verdict"]
        self.count += 1

    def sides_index(self):
        out = collections.defaultdict(set)
        for (j, st, a, b) in self.index:
            out[(j, st, a)].add(b)
        return out

    def lookup(self, a, b):
        """-> dict stage -> verdict for the entries matching the record pair (raw values)."""
        found = {}
        if not self.index:
            return found
        for stage, dc, cc in STAGES:
            ta, tb = _record_side(a, dc, cc), _record_side(b, dc, cc)
            v = self.index.get((a.get("JURIS_NAME", ""), stage, ta, tb))
            if v is not None:
                found[stage] = v
        return found


def _record_side(r, dc, cc):
    g = r.get
    return (str(g("YEAR", "")), g("STREET_ADDRESS", ""), g("APN", ""), g("JURS_TRACKING_ID", ""),
            g("PROJECT_NAME", ""), g("UNIT_CAT", ""), g("TENURE", ""), g(dc, ""), g(cc, ""),
            g("NOTES", ""))


def load_disambiguation(path):
    with open(path, encoding="utf-8") as fh:
        return Disambiguation(json.load(fh))


# --------------------------------------------------------------------------------------------
# Identity: relate(a, b, ctx)
# --------------------------------------------------------------------------------------------

class Ctx:
    """What a pair cannot know: project-number sets per (jurisdiction, filing) and the entries."""

    def __init__(self, project_numbers=None, disamb=None, both_in_filing=None, drop_codes=None, letter_streets=None):
        self.project_numbers = project_numbers or {}
        self.letter_streets = letter_streets or set()
        self.drop_codes = drop_codes or set()
        self.disamb = disamb or Disambiguation()
        self.both_in_filing = both_in_filing  # None: derive from the two records' YEAR


class Relation:
    __slots__ = ("verdict", "evidence", "kinds", "components", "entries")

    def __init__(self, verdict, evidence, kinds, components, entries):
        self.verdict, self.evidence, self.kinds = verdict, frozenset(evidence), frozenset(kinds)
        self.components, self.entries = components, entries

    def __repr__(self):
        return "Relation(%s, %s, %s)" % (self.verdict, sorted(self.evidence), sorted(self.kinds))


_VIEW_CACHE = {}


def _view(r):
    g = r.get
    k = (g("JURS_TRACKING_ID", ""), g("PROJECT_NAME", ""))
    v = _VIEW_CACHE.get(k)
    if v is None:
        v = (permit_tokens(k[0]), project_tokens(k[1]))
        _VIEW_CACHE[k] = v
    return v


def effective_tokens(r, ctx):
    """(tracking tokens, project-derived tokens) after removing project numbers (R2a)."""
    trk, prj = _view(r)
    j = r.get("JURIS_NAME", "")
    pn = ctx.project_numbers.get((j, str(r.get("YEAR", ""))), ())
    if pn:
        trk = [t for t in trk if not _matching_pn(t, pn, ctx, j)]
        prj = [t for t in prj if not _matching_pn(t, pn, ctx, j)]
    return trk, prj


def permit_relation(a, b, ctx):
    ta, pa = effective_tokens(a, ctx)
    tb, pb = effective_tokens(b, ctx)

    ja, jb = a.get("JURIS_NAME", ""), b.get("JURIS_NAME", "")

    def meet(xs, ys):
        return any(tok_equal(x, y, ctx, ja, jb) for x in xs for y in ys)

    # C6-2 (C6 settlement, 2026-11-29): when both records carry tracking ids and the keys are disjoint after
    # project-number and designator removal, the permits differ; a PROJECT_NAME id does not enter.
    if ta and tb:
        return "equal" if meet(ta, tb) else "differs"
    # A permit id read from PROJECT_NAME is equality evidence only, and only when a tracking id is missing:
    # it can make two permits equal, never different (identity item 2).
    return "equal" if meet(ta + pa, tb + pb) else "missing"


# ---- C6-12: a unit named in NOTES is the record's unit designator
_NOTES_DESIGNATOR = re.compile(r"^(?:(UNIT|APT|APARTMENT|SUITE|STE|BLDG|BUILDING|SPACE|SPC|SP|LOT|VILLA)\s*#?\s*|#\s*)([A-Z]?\d{1,4}[A-Z]?|[A-Z])"
                               r"(?:\s+OF\s+\d+)?$")
_NOTES_BARE_UNIT = re.compile(r"^([A-Z]\d{1,4})$")


def notes_unit(notes):
    """-> ('UNIT'|'BLDG'|..., identifier) when NOTES is only a unit or building designator (`B101`, `Unit A`, `#5`, `BLDG 8`,
    `Unit 130 of 135` reads `Unit 130`), else None."""
    s = _squash(notes).upper().rstrip(".")
    m = _NOTES_DESIGNATOR.match(s)
    if m:
        ident = m.group(2)
        return (_DESIG[m.group(1)] if m.group(1) else "UNIT", ident.lstrip("0") or "0" if ident.isdigit() else ident)
    m = _NOTES_BARE_UNIT.match(s)
    return ("UNIT", m.group(1)) if m else None


def _effective_parse(row, ctx):
    """Convention 20: a lone N/S/E/W after the street suffix is a unit designator when other records at the same house number and
    street (same jurisdiction) carry single-letter designators; otherwise it is a directional."""
    p = row_parsed(row)
    if p is None or ctx is None or not p["trail"] or (row.get("JURIS_NAME", ""), p["nums"], p["core"]) not in ctx.letter_streets:
        return p
    q = dict(p)
    q["unit"] = p["unit"] + (("UNIT", p["trail"]),)
    q["dir"] = tuple(d for d in p["dir"] if d != p["trail"])
    return q


def record_address_relation(a, b, ctx=None):
    """Address relation of two records, with C6-12: when a record's NOTES is a designator, its address carries none and the
    other record carries a designator in its NOTES or address, that designator is used for the address relation."""
    pa, pb = _effective_parse(a, ctx), _effective_parse(b, ctx)
    if pa is None or pb is None:
        return "m"
    na, nb = notes_unit(a.get("NOTES", "")), notes_unit(b.get("NOTES", ""))
    ua, ub = pa["unit"], pb["unit"]
    if not ua and na and (ub or nb):
        ua = (na,)
    if not ub and nb and (pa["unit"] or na):
        ub = (nb,)
    return _relation_of(pa, pb, ua, ub)


def _suffix_only_difference(a, b):
    """Convention 16: same number, name, units and (compatible) directional, different standard suffixes."""
    pa, pb = row_parsed(a), row_parsed(b)
    return (pa is not None and pb is not None and pa["nums"] == pb["nums"] and pa["core"] == pb["core"] and _units_equal(pa["unit"], pb["unit"])
            and _dir_compatible(pa["dir"], pb["dir"]) and pa["suffix"] and pb["suffix"] and pa["suffix"] != pb["suffix"])


# ---- C6-11: one house entered twice
def _planning_class(juris, token_text):
    t = re.sub(r"^[^A-Z0-9]+", "", token_text.upper())
    m = re.match(r"[A-Z]+", t)
    key = m.group(0) if m else "#" + re.sub(r"[A-Z]+", "A", re.sub(r"\d+", lambda x: "9" * min(len(x.group()), 9), t))
    return "PLANNING" if (juris, key) in PLANNING_KEYS else "BUILDING"


def _load_planning_keys():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "planning_prefixes.tsv")
    with open(path, encoding="utf-8") as fh:
        rows = [ln.rstrip("\n").split("\t") for ln in fh][1:]
    return frozenset((r[0], r[1]) for r in rows if len(r) >= 2)


# C6-11 (evidence settlement 2026-11-29): which id prefixes mark a planning case.  Copy of
# archive/evidence-2026-11-29/c6_11_12/v2/planning_prefixes.tsv (the 69 PLANNING rows; every other prefix is a building key).
PLANNING_KEYS = _load_planning_keys()
_ATTACHED = {"SFA", "2 TO 4", "5+"}


def _house_ids(r, ctx):
    """The record's usable permit tokens for C6-11: effective tracking tokens, less an id that is the record's street
    address (text starting with its house number) or has the shape of a parcel number."""
    p = row_parsed(r)
    house = p["nums"][0] if p is not None and p["nums"][0] != "@" else None
    out = []
    for t in effective_tokens(r, ctx)[0]:
        txt = t["text"]
        if house and re.match(r"^\s*0*%s\b\s*[A-Z]" % re.escape(house.lstrip("0")), txt):
            continue
        if re.fullmatch(r"\d{3,4}-\d{3,4}-\d{3,4}(?:-\d{3,4})?", txt):  # parcel-shaped: groups of 3 to 4 digits only
            continue
        out.append(t)
    return out


def _scope_differs(a, b):
    """(b) does not apply when NOTES or PROJECT_NAME name different scopes: JADU against ADU, or different square footage."""
    def facts(r):
        text = (r.get("NOTES", "") + " " + r.get("PROJECT_NAME", "")).upper()
        jadu, adu = bool(re.search(r"\bJADU\b", text)), bool(re.search(r"(?<![A-Z])ADU\b", text))
        sf = set(x.replace(",", "") for x in re.findall(r"(\d[\d,]*)\s*(?:SF\b|SQ\.?\s*FT|SQFT|SQUARE F)", text))
        return jadu and not adu, adu and not jadu, sf
    ja, aa, sa = facts(a)
    jb, ab, sb = facts(b)
    return (ja and ab) or (aa and jb) or bool(sa and sb and sa != sb)


def _sdate(row, dc):
    """The stage date C6-11 compares: the interpreted date of a `date_interpreted` cell (C6-24), else the entered date."""
    return row.get("_cmp_" + dc, row.get(dc, "")).strip()


def _shared_count_one_event(a, b):
    for _stage, dc, cc in STAGES:
        if _sdate(a, dc) and _sdate(a, dc) == _sdate(b, dc) and _count(a.get(cc, "")) == 1 == _count(b.get(cc, "")):
            return True
    return False


def _shared_completion(a, b):
    """C6-11: the stage-conflict limit does not apply when the records share a completion event (the same completion date, count 1 on
    both): one structure completes once."""
    dc, cc = next((d, c) for s, d, c in STAGES if s == "completion")
    return bool(_sdate(a, dc)) and _sdate(a, dc) == _sdate(b, dc) and _count(a.get(cc, "")) == 1 == _count(b.get(cc, ""))


def _same_house_base(a, b, comps):
    """The conditions both C6-11 exceptions share: address `eq` with a house number, the same UNIT_CAT, a shared count-1 stage event and no
    stage holding different dates or counts on the two records (the caller checks that no two_units verdict holds)."""
    pa, pb = row_parsed(a), row_parsed(b)
    return not (comps["address"] != "eq" or pa is None or pb is None or pa["nums"][0] == "@" or pb["nums"][0] == "@"
                or _squash(a.get("UNIT_CAT", "")).upper() != _squash(b.get("UNIT_CAT", "")).upper() or not _shared_count_one_event(a, b)
                or (_stage_conflict(a, b) and not _shared_completion(a, b)))


def _equal_id_sets(ia, ib, ctx, ja, jb):
    """Every id of one side equals some id of the other and the reverse (item 2 equality): the sets are equal, not merely
    overlapping."""
    return bool(ia and ib) and all(any(tok_equal(x, y, ctx, ja, jb) for y in ib) for x in ia) and all(any(tok_equal(x, y, ctx, ja, jb) for x in ia) for y in ib)


def _stage_conflict(a, b):
    """The rows hold a stage with different dates or counts (separate entries under R-2 / R4, not one entry written twice)."""
    return any(_count(a.get(cc, "")) > 0 and _count(b.get(cc, "")) > 0
               and (_sdate(a, dc) != _sdate(b, dc) or _count(a.get(cc, "")) != _count(b.get(cc, "")))
               for _s, dc, cc in STAGES)


def _same_permit_twice(a, b, ctx, comps):
    """C6-11 (b): two records of one filing with equal non-project permit id sets, one house, and none of the limits (different
    scopes; attached housing on different parcels)."""
    if not _same_house_base(a, b, comps):
        return False
    if not _equal_id_sets(_house_ids(a, ctx), _house_ids(b, ctx), ctx, a.get("JURIS_NAME", ""), b.get("JURIS_NAME", "")):
        return False
    if _scope_differs(a, b):
        return False
    na, nb = _squash(a.get("NOTES", "")).upper(), _squash(b.get("NOTES", "")).upper()
    if na and nb and na != nb:  # J2: records whose NOTES differ merge only by a per-case verdict
        return False
    return not (_squash(a.get("UNIT_CAT", "")).upper() in _ATTACHED and comps["parcel"] == "differs")


def _house_rule(a, b, ctx, comps, both):
    """C6-11: "a" (planning against building), "b" (the same permit ids twice in one filing) or None."""
    if not _same_house_base(a, b, comps):
        return None
    ja, jb = a.get("JURIS_NAME", ""), b.get("JURIS_NAME", "")
    ia, ib = _house_ids(a, ctx), _house_ids(b, ctx)
    if not ia or not ib:
        return None
    overlap = any(tok_equal(x, y, ctx, ja, jb) for x in ia for y in ib)
    ca, cb = {_planning_class(ja, x["text"]) for x in ia}, {_planning_class(jb, x["text"]) for x in ib}
    if not overlap and {tuple(ca), tuple(cb)} == {("PLANNING",), ("BUILDING",)}:
        return "a"
    return "b" if both and _same_permit_twice(a, b, ctx, comps) else None


def relate(a, b, ctx, ignore_one_unit=False):
    both = ctx.both_in_filing
    if both is None:
        both = str(a.get("YEAR", "")) == str(b.get("YEAR", ""))
    entries = ctx.disamb.lookup(a, b)
    if ignore_one_unit:  # C6-23: the relation at a stage the entries do not name
        entries = {s: v for s, v in entries.items() if v not in ONE_UNIT_VERDICTS}
    verdicts = set(entries.values())
    comps = {
        "permit": permit_relation(a, b, ctx),
        "parcel": parcel_relation(a.get("APN", ""), a.get("PRIOR_APN", ""),
                                  b.get("APN", ""), b.get("PRIOR_APN", "")),
        "address": record_address_relation(a, b, ctx),
    }
    # Convention 16: different standard suffixes read `pre` when both parcel and permit are equal
    if comps["address"] == "ne" and _suffix_only_difference(a, b) and comps["parcel"] == "equal" and comps["permit"] == "equal":
        comps["address"] = "pre"
    cat_diff = _squash(a.get("UNIT_CAT", "")).upper() != _squash(b.get("UNIT_CAT", "")).upper()
    ten_diff = _squash(a.get("TENURE", "")).upper() != _squash(b.get("TENURE", "")).upper()
    comps["category"] = "differs" if (cat_diff or ten_diff) else "equal"
    kinds = set()
    if cat_diff:
        kinds.add("category")
    if ten_diff:
        kinds.add("tenure")
    if comps["permit"] == "differs":
        kinds.add("permit")
    if comps["parcel"] == "differs":
        kinds.add("parcel")
    if comps["address"] in ("umiss", "unit_ne"):
        kinds.add("unit_suffix")
    if len(verdicts) > 1:
        raise ValueError("pair matches entries with different verdicts: %r" % sorted(verdicts))
    if verdicts & set(ONE_UNIT_VERDICTS):  # a same_unit/one_unit entry forces SAME
        return Relation("SAME", (), kinds, comps, entries)
    addr = comps["address"]
    linked = addr in ("eq", "pre", "umiss", "unit_ne") or (addr == "m" and comps["permit"] == "equal")
    if not linked:
        return Relation("UNRELATED", (), kinds, comps, entries)
    if "project_unit_reconcile" in verdicts:  # stays NEAR, routed to P7
        return Relation("NEAR", (), kinds, comps, entries)
    evidence = set()
    if "two_units" in verdicts:
        evidence.add("case_file")
    # C6-16: different valid APNs at an intersection address are evidence of two
    if addr == "eq" and comps["parcel"] == "differs":
        pa_ = row_parsed(a)
        if pa_ is not None and pa_["nums"][0] == "@" and pa_["core"][0] == "X":  # a street named X with house number 1520 is no intersection
            evidence.add("intersection_apns")
    if kinds:
        if "permit" in kinds:
            evidence.add("permit_differs")
        if both:
            evidence.add("both_in_filing")
    if evidence and not (evidence <= {"permit_differs", "both_in_filing"} and "two_units" not in verdicts
                         and _house_rule(a, b, ctx, comps, both)):
        return Relation("TWO_UNITS", evidence, kinds, comps, entries)
    if evidence:  # C6-11: one house entered twice
        return Relation("SAME", (), kinds, comps, entries)
    return Relation("NEAR" if kinds else "SAME", (), kinds, comps, entries)


def build_context(rows, disamb=None):
    """Project-number sets (R2a): a permit token on two or more different addresses (relation ne)
    in one jurisdiction and filing.  READING_PN_ADDRESS: addresses are distinguished by
    (house numbers, street name), so variants of one address do not count as different.  Two tokens are one token when
    they share an equality form (item 2: `RPPL2023004109` and `PRJ2023-004109` after the J3 prefix, `SPR23-059` and
    `RESI23-0059` after the year rule), so a project number is a set of forms."""
    # C6-13 census: inner codes that distinguish ids sharing an address in the jurisdiction are labels
    label_seen = collections.defaultdict(lambda: collections.defaultdict(set))
    for r in rows:
        ak = _row_key(r)
        if ak is None:
            continue
        for t in _view(r)[0]:
            if t["code"]:
                label_seen[(r.get("JURIS_NAME", ""), _norm_runs(t["code"][1]), ak)][t["code"][0]].add(1)
    drop_codes = {(j, c) for (j, _k, _a), codes in label_seen.items() if len(codes) >= 2 for c in codes}
    ctx0 = Ctx(drop_codes=drop_codes)
    per_filing = collections.defaultdict(list)       # (j, y) -> [(token, address key)]
    for r in rows:
        ak = _row_key(r)
        if ak is None:
            continue
        j = r.get("JURIS_NAME", "")
        trk, prj = _view(r)
        for t in trk + prj:
            per_filing[(j, str(r.get("YEAR", "")))].append((t, ak))
    by_juris = collections.defaultdict(lambda: collections.defaultdict(list))   # j -> form -> project-number tokens
    for (j, _y), items in per_filing.items():
        parent = list(range(len(items)))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        buckets = collections.defaultdict(list)
        for n, (tok, _ak) in enumerate(items):
            for f in token_forms(tok, ctx0, j):
                buckets[f].append(n)
        for members_ in buckets.values():
            for x in range(len(members_)):
                for y in range(x + 1, len(members_)):
                    nx, ny = members_[x], members_[y]
                    if find(nx) != find(ny) and tok_equal(items[nx][0], items[ny][0], ctx0, j, j):
                        parent[find(nx)] = find(ny)
        addrs = collections.defaultdict(set)
        for n, (tok, ak) in enumerate(items):
            addrs[find(n)].add(ak)
        for n, (tok, ak) in enumerate(items):
            if len(addrs[find(n)]) >= 2:
                for f in token_forms(tok, ctx0, j):
                    if tok not in by_juris[j][f]:
                        by_juris[j][f].append(tok)
    # Identity item 3 (convention, 2026-11-26): a token that is a project number in any filing of a jurisdiction is one
    # in every filing of it.
    pn = {(r.get("JURIS_NAME", ""), str(r.get("YEAR", ""))): by_juris[r.get("JURIS_NAME", "")] for r in rows
          if by_juris.get(r.get("JURIS_NAME", ""))}
    # Convention 20 census: houses (jurisdiction, house numbers, street name) where some record carries a single-letter designator
    letter_streets = set()
    for r in rows:
        p = row_parsed(r)
        if p is not None and any(len(u[1]) == 1 and u[1].isalpha() for u in p["unit"]):
            letter_streets.add((r.get("JURIS_NAME", ""), p["nums"], p["core"]))
    return Ctx(pn, disamb, drop_codes=drop_codes, letter_streets=letter_streets)


# --------------------------------------------------------------------------------------------
# Frame loading, cells
# --------------------------------------------------------------------------------------------

def _int(text):
    t = (text or "").strip()
    return int(t) if re.fullmatch(r"\d+", t) else None


def _date_year(text):
    """READING_READABLE_DATE: a readable date is YYYY-MM-DD naming a real calendar day."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", (text or "").strip())
    if not m:
        return None
    try:
        datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return int(m.group(1))


def _count(text):
    """READING_COUNT: a positive integer count is digits, optionally followed by `.0`."""
    m = re.fullmatch(r"(\d+)(?:\.0+)?", (text or "").strip())
    return int(m.group(1)) if m else 0


def load_frame(path):
    """Read a pre-filter dump (69 source columns, plus `src` when written by the cleaner)."""
    csv.field_size_limit(2 ** 30)
    rows = []
    with open(path, newline="", encoding="utf-8", errors="replace") as fh:
        rd = csv.reader(fh)
        header = next(rd)
        for pos, rec in enumerate(rd, 1):
            row = dict(zip(header, rec))
            row["src"] = int(row["src"]) if "src" in row else pos
            rows.append(row)
    return rows


class Cell:
    __slots__ = ("src", "stage", "date", "cdate", "count", "dyear", "fyear", "undated", "status", "out",
                 "rule", "dest", "related", "flags", "note", "gap")

    def __init__(self, src, stage, date, count, dyear, fyear):
        self.src, self.stage, self.date, self.count = src, stage, date, count
        self.cdate = date             # the date P6 compares: the interpreted date for a `date_interpreted` cell (C6-24)
        self.dyear, self.fyear = dyear, fyear
        self.undated = dyear is None
        self.status = "live"          # live | settled | undet
        self.out = None               # kept | blanked | relocated | deduplicated | removed
        self.rule, self.dest, self.related, self.note, self.gap = "", None, None, "", ""
        self.flags = []

    def key(self):
        return (self.src, self.stage)


class Result:
    def __init__(self, rows):
        self.rows = {r["src"]: r for r in rows}
        self.cols = [c for c in (rows[0].keys() if rows else ()) if c != "src" and c not in IDENTITY_IGNORED_COLUMNS]
        self.cells = []
        self.cell_at = {}
        self.row_out = {}       # src -> dict(outcome, rule, related, flags, note)
        self.dead = set()       # srcs deduplicated or removed before P6
        self.rel = {}           # (i, j) i<j -> Relation
        self.cluster = {}       # src -> cluster id (min src of the SAME-connected component)
        self.members = {}       # cluster id -> sorted srcs
        self.near = collections.defaultdict(set)
        self.reconcile = set()  # (i, j) pairs with a project_unit_reconcile entry
        self.undet_groups = []  # dict(gap, cells, stage_units)
        self.interp = {}        # (src, stage) -> (entered, interpreted, reason)
        self.typos = []         # Copies row: dict(src, survivor, column, value) per merged-away copy
        self.same_nb = {}       # src -> srcs it is directly SAME with (before ownership and the C6-22 guard)
        self.same_links = set()  # SAME links kept by ownership and the C6-22 guard
        self.stage_ordinary = {}  # (i, j, stage) -> the pair's relation without its one-unit entries, at a stage the entries do not name (C6-23)
        self.separate = set()   # (i, j, stage): same-filing rows whose counts differ while the dates agree (separate entries)

    def set_row(self, src, outcome, rule="", related=None, note=""):
        cur = self.row_out.setdefault(src, {"outcome": "kept", "rule": "", "related": None, "flags": set(), "note": ""})
        cur.update(outcome=outcome, rule=rule, related=related)
        if note:
            cur["note"] = (cur["note"] + ";" + note).strip(";")

    def flag_row(self, src, token):
        cur = self.row_out.setdefault(src, {"outcome": "kept", "rule": "", "related": None, "flags": set(), "note": ""})
        cur["flags"].add(token)


def _in_window(y):
    return y in VALID_YEARS


# --------------------------------------------------------------------------------------------
# P2 gate, P2b date interpretation, P3 cells
# --------------------------------------------------------------------------------------------

_DC_ID = ("JURIS_NAME", "CNTY_NAME", "YEAR", "APN", "STREET_ADDRESS", "JURS_TRACKING_ID",
          "PROJECT_NAME", "UNIT_CAT", "TENURE")


def _row_cells(R, row, fyear, interp_year=None):
    out = []
    for stage, dc, cc in STAGES:
        n = _count(row.get(cc, ""))
        if n <= 0:
            continue
        dy = _date_year(row.get(dc, ""))
        if (row["src"], stage) in R.interp and dy is not None:
            dy = int(R.interp[(row["src"], stage)][1][:4])
        cell = Cell(row["src"], stage, row.get(dc, ""), n, dy, fyear)
        if (row["src"], stage) in R.interp and dy is not None:
            cell.cdate = R.interp[(row["src"], stage)][1]
        out.append(cell)
    return out


def _p2_gate(R):
    alive = []
    for src in sorted(R.rows):
        row = R.rows[src]
        fy = _int(row.get("YEAR"))
        if fy is None or not _in_window(fy):
            R.set_row(src, "removed", "invalid_filing_year")
            R.dead.add(src)
            for c in _row_cells(R, row, fy):
                c.status, c.out, c.rule = "settled", "removed", "invalid_filing_year"
                R.cells.append(c)
                R.cell_at[c.key()] = c
        else:
            alive.append(row)
    return alive


def _p2b_interpret(R, alive, entries, strict):
    """Each entry must match exactly one raw cell by identity columns, stage and entered date."""
    index = collections.defaultdict(list)
    for row in alive:
        index[tuple(row.get(c, "") for c in _DC_ID)].append(row)
    for e in entries:
        stage = STAGE_CODES.get(e["stage"], e["stage"])
        dc = STAGE_COLS[stage][0]
        cand = [r for r in index.get(tuple(str(e.get(c, "")) for c in _DC_ID), ())
                if r.get(dc, "") == e["date_as_entered"] and _count(r.get(STAGE_COLS[stage][1], "")) > 0]
        if len(cand) != 1:
            if not cand and not strict:
                continue
            raise ValueError("date interpretation entry matches %d cells: %r" % (len(cand), e))
        R.interp[(cand[0]["src"], stage)] = (e["date_as_entered"], e["interpreted_date"], e.get("reason", ""))
        cand[0]["_cmp_" + dc] = e["interpreted_date"]  # C6-24: C6-11's shared-event check reads it


def _p3_cells(R, alive):
    for row in alive:
        fy = int(row["YEAR"])
        for c in _row_cells(R, row, fy):
            if (c.src, c.stage) in R.interp:
                ent, interp, _ = R.interp[(c.src, c.stage)]
                c.flags.append("date_interpreted")
                c.note = "date_interpreted: %s -> %s" % (ent, interp)
            R.cells.append(c)
            R.cell_at[c.key()] = c


# --------------------------------------------------------------------------------------------
# P4 identity over the frame: blocked candidate pairs, SAME clusters
# --------------------------------------------------------------------------------------------

def _record_designators(r):
    p = row_parsed(r)
    own = tuple(p["unit"]) if p is not None else ()
    return own or ((notes_unit(r.get("NOTES", "")),) if notes_unit(r.get("NOTES", "")) else ())


def _shared_events(R, r, o):
    """Stage events (same stage, date and count) two records share; an interpreted cell holds its interpreted date (C6-24)."""
    def date(rec, stage, dc):
        interp = R.interp.get((rec["src"], stage))
        return interp[1] if interp else rec.get(dc, "").strip()
    return sum(1 for s, dc, cc in STAGES if date(r, s, dc) and date(r, s, dc) == date(o, s, dc)
               and _count(r.get(cc, "")) == _count(o.get(cc, "")) > 0)


def _triangle_owner(R, ctx, k, cands, same_set):
    """C6-15: the partner that owns record k, by the ranking: permit key, unit designator, stage event (the partners sharing
    the most stage events), parcel, a SAME link over a NEAR link, the earliest filing.  Each key narrows the candidates only
    when it names some of them."""
    rk = R.rows[k]
    crits = (
        lambda u: permit_relation(rk, R.rows[u], ctx) == "equal",
        lambda u: bool(_record_designators(rk)) and _units_equal(_record_designators(rk), _record_designators(R.rows[u])),
        lambda u: _shared_events(R, rk, R.rows[u]) == max(_shared_events(R, rk, R.rows[v]) for v in cands) > 0,
        lambda u: parcel_relation(rk.get("APN", ""), rk.get("PRIOR_APN", ""), R.rows[u].get("APN", ""), R.rows[u].get("PRIOR_APN", "")) == "equal",
        lambda u: (min(k, u), max(k, u)) in same_set,  # a SAME link over a NEAR link
        lambda u: _squash(rk.get("UNIT_CAT", "")).upper() == _squash(R.rows[u].get("UNIT_CAT", "")).upper(),  # the same UNIT_CAT
    )
    for crit in crits:
        hit = [u for u in cands if crit(u)]
        if hit:
            cands = hit
    return min(cands, key=lambda u: (int(R.rows[u]["YEAR"]), u))


def _p4_relations(R, alive, disamb):
    ctx = build_context(alive, disamb)
    R.ctx = ctx
    blocks = collections.defaultdict(list)
    for r in alive:
        jc = (r["JURIS_NAME"], r["CNTY_NAME"])
        trk, prj = effective_tokens(r, ctx)
        for t in trk + prj:
            for f in token_forms(t, ctx, r["JURIS_NAME"]):
                blocks[("P", jc, f)].append(r["src"])
        ak = _row_key(r)
        if ak:
            core = ak[1]
            first = row_parsed(r)["core"][0]
            # the key's numbers are sorted: a list is found whatever its order; the street name is found by its first word (a locality
            # tail follows it) and with its internal spaces removed (convention 25(d): `MAUNALOA` = `MAUNA LOA`)
            blocks[("A", jc, ak[0][0], first)].append(r["src"])
            if isinstance(core, str):
                blocks[("A", jc, ak[0][0], core)].append(r["src"])
    pairs = set()
    for members in blocks.values():
        if len(members) > 1:
            u = sorted(set(members))
            for x in range(len(u)):
                for y in range(x + 1, len(u)):
                    pairs.add((u[x], u[y]))
    if disamb is not None and disamb.count:
        sides = disamb.sides_index()
        want = {(j, st, a) for (j, st, a) in sides}
        have = collections.defaultdict(list)
        for r in alive:
            for stage, dc, cc in STAGES:
                k = (r["JURIS_NAME"], stage, _record_side(r, dc, cc))
                if k in want:
                    have[k].append(r["src"])
        for (j, st, a), bs in sides.items():
            for sa in have.get((j, st, a), ()):
                for b in bs:
                    for sb in have.get((j, st, b), ()):
                        if sa != sb:
                            pairs.add((min(sa, sb), max(sa, sb)))
    parent = {r["src"]: r["src"] for r in alive}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    same_edges, near_edges = [], []
    for (i, j) in sorted(pairs):
        a, b = R.rows[i], R.rows[j]
        if (a["JURIS_NAME"], a["CNTY_NAME"]) != (b["JURIS_NAME"], b["CNTY_NAME"]):
            continue
        rel = relate(a, b, ctx)
        R.rel[(i, j)] = rel
        if set(rel.entries.values()) & set(ONE_UNIT_VERDICTS):
            # C6-23: a per-case entry applies to the stage it names only; the other stages read the ordinary relation
            ordinary = relate(a, b, ctx, True)
            for stage, _dc, _cc in STAGES:
                if rel.entries.get(stage) not in ONE_UNIT_VERDICTS:
                    R.stage_ordinary[(i, j, stage)] = ordinary
        if rel.verdict == "SAME":
            same_edges.append((i, j))
        elif rel.verdict == "NEAR":
            if "project_unit_reconcile" in set(rel.entries.values()):
                R.reconcile.add((i, j))
            elif rel.components["address"] != "unit_ne":  # C6-19: a `unit_ne` link (different designators) joins no cells
                near_edges.append((i, j))
    # C6-15 (triangle ownership): a record SAME with two records that are two projects (TWO_UNITS or UNRELATED) belongs to
    # exactly one of them: the partner sharing its permit key; else its unit designator; else a stage event (same stage, date and
    # count); else its parcel; else a SAME link over a NEAR link; else the earliest filing.  The same ranking decides which group
    # a record joins when it is linked (SAME or NEAR) to two projects.  Its links to the partners that are two projects with the
    # owner drop.
    same_set = set(same_edges)
    R.same_nb = collections.defaultdict(set)
    for i, j in same_edges:
        R.same_nb[i].add(j)
        R.same_nb[j].add(i)
    nb = collections.defaultdict(set)
    for i, j in same_edges + near_edges:
        nb[i].add(j)
        nb[j].add(i)
    two_cache = {}

    def two_projects(u, v):
        k_ = (min(u, v), max(u, v))
        if k_ not in two_cache:
            ra, rb = R.rows[k_[0]], R.rows[k_[1]]
            if (ra["JURIS_NAME"], ra["CNTY_NAME"]) != (rb["JURIS_NAME"], rb["CNTY_NAME"]):
                two_cache[k_] = True
            else:
                rel_ = R.rel[k_] if k_ in R.rel else relate(ra, rb, ctx)
                # C6-19: different unit designators (`unit_ne`) are two projects for ownership, as are TWO_UNITS and UNRELATED
                two_cache[k_] = rel_.verdict in ("TWO_UNITS", "UNRELATED") or rel_.components["address"] == "unit_ne"
        return two_cache[k_]

    dropped = set()
    changed = True
    while changed:  # an ownership decision changes the groups the next one sees: repeat until none changes
        changed = False
        for k in sorted(nb, key=lambda s: (int(R.rows[s]["YEAR"]), tuple(R.rows[s].get(c, "") for c in R.cols), s)):  # not by file position
            partners = sorted(u for u in nb[k] if (min(k, u), max(k, u)) not in dropped)
            if len(partners) < 2:
                continue
            # the partners fall into groups (linked to each other by SAME links); two groups are two projects when some pair
            # across them is
            parent_g = {u: u for u in partners}

            def find_g(x):
                while parent_g[x] != x:
                    parent_g[x] = parent_g[parent_g[x]]
                    x = parent_g[x]
                return x

            for x, u in enumerate(partners):
                for v in partners[x + 1:]:
                    if (min(u, v), max(u, v)) in same_set and (min(u, v), max(u, v)) not in dropped:
                        parent_g[find_g(u)] = find_g(v)
            groups_g = collections.defaultdict(list)
            for u in partners:
                groups_g[find_g(u)].append(u)
            gl = list(groups_g.values())
            conflicting = {id_ for x, ga in enumerate(gl) for gb in gl[x + 1:]
                           if any(two_projects(u, v) for u in ga for v in gb) for id_ in (id(ga), id(gb))}
            if not conflicting:
                continue
            cands = sorted(u for g_ in gl if id(g_) in conflicting for u in g_)
            owner = _triangle_owner(R, ctx, k, cands, same_set)
            og = next(g_ for g_ in gl if owner in g_)
            for g_ in gl:
                if id(g_) in conflicting and g_ is not og and any(two_projects(u, v) for u in g_ for v in og):
                    dropped |= {(min(k, u), max(k, u)) for u in g_}
                    changed = True
    same_edges = [e for e in same_edges if e not in dropped]
    for i, j in near_edges:
        if (i, j) not in dropped:
            R.near[i].add(j)
            R.near[j].add(i)
    # P4: "An explicit or computed two-unit relation remains a distinction even if both records match a third": the pruned
    # SAME links (triangle ownership above) then join the clusters.
    # C6-22: no unit contains two records that are two projects (TWO_UNITS, UNRELATED, `unit_ne`): a link that would join two components
    # holding such a pair is refused (the chain case through several permit-less records, which the ownership above does not see);
    # links are taken in an order that does not depend on file position.
    conflict = collections.defaultdict(set)
    for (i, j), rel in R.rel.items():
        if rel.verdict in ("TWO_UNITS", "UNRELATED") or rel.components["address"] == "unit_ne":
            conflict[i].add(j)
            conflict[j].add(i)
    comp = {s: {s} for s in parent}
    forbidden = {s: set(conflict.get(s, ())) for s in parent}
    canon = lambda s: (int(R.rows[s]["YEAR"]), tuple(R.rows[s].get(c, "") for c in R.cols))
    def link_rank(e):
        """C6-15's ranking applied to a link: the permit key, the unit designator, the stage events, the parcel, then a canonical order."""
        ra, rb = R.rows[e[0]], R.rows[e[1]]
        des = _record_designators(ra)
        return (permit_relation(ra, rb, ctx) != "equal", not (des and _units_equal(des, _record_designators(rb))), -_shared_events(R, ra, rb),
                parcel_relation(ra.get("APN", ""), ra.get("PRIOR_APN", ""), rb.get("APN", ""), rb.get("PRIOR_APN", "")) != "equal",
                sorted((canon(e[0]), canon(e[1]))))

    for i, j in sorted(same_edges, key=link_rank):
        ri, rj = find(i), find(j)
        if ri == rj:
            R.same_links.add((i, j))
        elif not (comp[ri] & forbidden[rj]):
            parent[ri] = rj
            comp[rj] |= comp.pop(ri)
            forbidden[rj] |= forbidden.pop(ri)
            R.same_links.add((i, j))  # a link that joined (or lay inside) a unit
    groups = collections.defaultdict(list)
    for r in alive:
        groups[find(r["src"])].append(r["src"])
    for members in groups.values():
        members.sort()
        for s in members:
            R.cluster[s] = members[0]
        R.members[members[0]] = members


# --------------------------------------------------------------------------------------------
# P5 row level
# --------------------------------------------------------------------------------------------

def _kill_row(R, src, rule, related):
    """The row adds nothing: row and every cell of it are deduplicated (related = survivor)."""
    R.set_row(src, "deduplicated", rule, related)
    R.dead.add(src)
    for stage, _, _ in STAGES:
        c = R.cell_at.get((src, stage))
        if c is not None:
            c.status, c.out, c.rule, c.related = "settled", "deduplicated", rule, related


def _coord_recurs(R, src):
    row = R.rows[src]
    lat, lon = row.get("LATITUDE", ""), row.get("LONGITUDE", "")
    if not (lat.strip() and lon.strip()):
        return False
    for s in R.members.get(R.cluster.get(src), ()):
        q = R.rows[s]
        if q["YEAR"] != row["YEAR"] and (q.get("LATITUDE", ""), q.get("LONGITUDE", "")) == (lat, lon):
            return True
    return False


def _other_filing_cells(R, src, stage):
    fy = R.rows[src]["YEAR"]
    out = []
    # evidence of two reads every direct SAME neighbour as well as the cluster: a later filing that shows the unit as two records,
    # one per date, is TWO_UNITS between them and so is no single cluster (Beaudry)
    for s in sorted(set(R.members.get(R.cluster.get(src), ())) | R.same_nb.get(src, set())):
        if R.rows[s]["YEAR"] != fy:
            c = R.cell_at.get((s, stage))
            if c is not None and not c.undated:
                out.append(c)
    return out


def _group_units(cells):
    """Per stage: (stage, candidate destination years, units certain, units possible)."""
    out = []
    for stage, _, _ in STAGES:
        sc = [c for c in cells if c.stage == stage]
        if not sc:
            continue
        years = frozenset(c.dyear if c.dyear is not None else c.fyear for c in sc)
        n = max(c.count for c in sc)
        certain = len(years) == 1 and all(_in_window(y) for y in years)
        out.append((stage, years, n if certain else 0, n))
    return out


def _mark_undet(R, srcs, gap):
    cells = [R.cell_at[(s, st)] for s in srcs for st, _, _ in STAGES if (s, st) in R.cell_at
             and R.cell_at[(s, st)].status == "live"]
    for c in cells:
        c.status, c.gap = "undet", gap
    for s in srcs:
        R.set_row(s, "undetermined", gap)
    R.undet_groups.append({"gap": gap, "cells": [c.key() for c in cells], "stage_units": _group_units(cells)})


def _p6_duplicate_entries(R):
    """C6-11 (a) and (b), also for SAME pairs: the shared count-1 stage event is one project entered twice.  The cell merge runs after P6
    (so after C6-15 and C6-22 ownership) and blanks the later copy only while the earlier copy is counted."""
    for (i, j), rel in sorted(R.rel.items()):
        A, B = R.rows[i], R.rows[j]
        if rel.verdict != "SAME" or rel.entries or A["YEAR"] != B["YEAR"] or not _house_rule(A, B, R.ctx, rel.components, True):
            continue
        for stage, dc, cc in STAGES:
            ci, cj = R.cell_at.get((i, stage)), R.cell_at.get((j, stage))
            if (ci and cj and ci.cdate == cj.cdate and ci.count == cj.count == 1
                    and ci.status == cj.status == "settled" and ci.out in ("kept", "relocated") and cj.out in ("kept", "relocated")):
                cj.out, cj.rule, cj.related, cj.dest = "deduplicated", "duplicate_entry", i, None


def _same_filing_pair(R, i, j):
    A, B = R.rows[i], R.rows[j]
    rel = R.rel[(i, j)]
    merged = False
    for stage, verdict in rel.entries.items():
        if verdict in ONE_UNIT_VERDICTS:
            ci, cj = R.cell_at.get((i, stage)), R.cell_at.get((j, stage))
            live = bool(ci and cj and ci.status == cj.status == "live")
            if live and (ci.date, ci.count) == (cj.date, cj.count):
                cj.status, cj.out, cj.rule, cj.related = "settled", "deduplicated", "case_file_merge", i
                R.row_out.setdefault(i, {"outcome": "kept", "rule": "", "related": None, "flags": set(), "note": ""})
                if verdict == "one_unit_concat_notes":
                    R.row_out[i]["note"] = (R.row_out[i]["note"] + ";notes_concat:%d" % j).strip(";")
            elif live and ci.count == cj.count:
                # R-2 (and the Riverside verdicts): the entry says one unit, so two dates in one filing are one
                # unit and the survivor order picks the date.
                _one_date_pair(R, i, j, STAGE_COLS[stage][0])
                if verdict == "one_unit_concat_notes":
                    R.row_out.setdefault(i, {"outcome": "kept", "rule": "", "related": None, "flags": set(), "note": ""})
                    R.row_out[i]["note"] = (R.row_out[i]["note"] + ";notes_concat:%d" % j).strip(";")
            merged = True
    if merged:
        return
    diff = [c for c in R.cols if A.get(c, "") != B.get(c, "")]
    if len(diff) == 1 and diff[0] in DATE_COLS:
        # C6-9: rows that R3 counts one unit per row are not merged by D1t or R-2 (nothing names them as one unit)
        if _unit_naming(R, A) and _unit_naming(R, B):
            _one_date_pair(R, i, j, diff[0])
        return
    # R4: separate entries.  Convention: equal dates with different counts are flagged.
    for stage, dc, cc in STAGES:
        if A.get(dc, "") and A.get(dc, "") == B.get(dc, "") and _count(A.get(cc, "")) != _count(B.get(cc, "")):
            R.flag_row(i, "same_filing_count_differs")
            R.flag_row(j, "same_filing_count_differs")
            R.separate.add((i, j, stage))


def survivor_order(cands, agreed, fy):
    """Survivor order of R-2, D1t (R3) and P6 rule 5 (openspec rulings table, R-2 row): the value
    other filings agree with, else the in-year date, else the first copy in file order.
    cands: [(item, value, date_year)] in file order; agreed: set of values; fy: the filing year.
    A step decides only when it names exactly one value (two agreed values, or two in-year values,
    name none).  Returns (item, used_first_copy)."""
    for pred in (lambda v, y: v in agreed, lambda v, y: y == fy):
        values = {v for _, v, y in cands if pred(v, y)}
        if len(values) == 1:
            v = next(iter(values))
            return next(it for it, vv, _ in cands if vv == v), False
    return cands[0][0], True


def _one_date_pair(R, i, j, dcol):
    A, B = R.rows[i], R.rows[j]
    stage = next(s for s, d, _ in STAGES if d == dcol)
    cc = STAGE_COLS[stage][1]
    dA, dB = A[dcol], B[dcol]
    yA, yB = _date_year(dA), _date_year(dB)
    cnt = _count(A.get(cc, ""))
    if yA is None or yB is None or cnt <= 0:
        return  # no two readable dates: nothing to merge, rows stay separate entries
    d1t = len(dA) == len(dB) and sum(x != y for x, y in zip(dA, dB)) == 1
    others = [c for c in _other_filing_cells(R, i, stage) if c.count == cnt]
    by_rec = collections.defaultdict(set)
    for c in others:
        by_rec[c.src].add(c.date)
    two_elsewhere = False
    by_fil = collections.defaultdict(list)
    for s, dates in by_rec.items():
        by_fil[R.rows[s]["YEAR"]].append(dates)
    for recs in by_fil.values():
        for x in range(len(recs)):
            for y in range(len(recs)):
                if x != y and dA in recs[x] and dB in recs[y]:
                    two_elsewhere = True
    if two_elsewhere:  # R-2 and D1t alike (Revision 16): evidence of two units, separate entries
        return
    agree = {d for d in (dA, dB) if any(c.date == d for c in others)}
    # Both dates agreed with by different filings and no filing showing two records: one unit, and the
    # survivor order picks the date (Revision 15: the both-dates-agree case).
    surv, fallback = survivor_order([(i, dA, yA), (j, dB, yB)], agree, int(A["YEAR"]))
    loser = j if surv == i else i
    rule = "d1t" if d1t else "same_filing_one_date"
    if any(A.get(c, "") != B.get(c, "") for c in R.cols if c != dcol):
        # the rows also differ elsewhere (a case-file entry): only the date cell of the loser merges
        lc = R.cell_at[(loser, stage)]
        lc.status, lc.out, lc.rule, lc.related = "settled", "deduplicated", rule, surv
    else:
        _kill_row(R, loser, "d1t" if d1t else "same_filing_one_date", surv)
    c = R.cell_at.get((surv, stage))
    if fallback and c is not None:
        c.note = "missing_fact=which date is true;source=jurisdiction permit record"


# READING_COPY_MISSING: the Copies row says "missing (a blank tracking id)"; a field is missing when its
# value is empty after trimming, in any column.
# NAMED_MALFORMED_APN_COPY (Copies row, Diego 2026-11-26): "malformed (Hemet APN `22197`)".  Item 6 (2026-11-27)
# makes `22197` a valid APN for identity, so the Copies row's own example is a named value here, not a reading of
# `_apn_state`.  The P4/P5 handoff adds that the named copy "ignores its two mirrored parcel fields" (APN and
# PRIOR_APN both read `22197`) "when checking the other 67 fields".
NAMED_MALFORMED_APNS = frozenset({"22197"})
# READING_COPY_MALFORMED: any other malformed field is an APN the identity function reads as unknown (damaged).
def item1_missing(col, value):
    """Identity item 1 applied to one column: blank, a missing token (`NA`, `NONE`, `NULL` in any case or punctuation), and for the
    identifier columns a tracking-id placeholder or digit-less value, a placeholder or digit-less APN.  The no-digit predicate does
    not apply to PROJECT_NAME or STREET_ADDRESS (C6-1, C6-7): a digit-free real name still names a project."""
    v = _squash(value)
    if not v:
        return True
    if re.sub(r"[^A-Z0-9]", "", v.upper()) in _MISSING_WORDS:
        return True
    if col == "JURS_TRACKING_ID":
        return tracking_missing(v)
    if col in ("APN", "PRIOR_APN"):
        return _apn_state(v)[0] == "missing"
    return False


def _copy_field_bad(col, value):
    # C6-1: any column missing under item 1 ("blank, or a missing token such as `N/A`")
    if item1_missing(col, value):
        return "missing"
    if col == "APN" and _squash(value) in NAMED_MALFORMED_APNS:
        return "malformed"
    if col == "APN" and _apn_state(value)[0] == "unknown":
        return "malformed"
    return ""


def _p5_copies(R, alive):
    """Copies (openspec rulings table): a row identical to another in every column but one, where its
    value is missing or malformed, merges into the intact row; the field goes to possible_typos."""
    cols = R.cols
    vals = {r["src"]: tuple(r.get(c, "") for c in cols) for r in alive}
    bad_cols = collections.defaultdict(set)      # column -> blocks holding a row with a bad value there
    blocks = collections.defaultdict(list)
    for r in alive:
        blk = (r["JURIS_NAME"], r["CNTY_NAME"], r["YEAR"])
        blocks[blk].append(r["src"])
        for k, c in enumerate(cols):
            if _copy_field_bad(c, vals[r["src"]][k]):
                bad_cols[c].add(blk)
    # one field per column, plus the named copy's two mirrored parcel fields compared as one field
    fields = [(k, (k,)) for k in range(len(cols))]
    if "APN" in cols and "PRIOR_APN" in cols:
        fields.append((cols.index("APN"), (cols.index("APN"), cols.index("PRIOR_APN"))))
    for k, dropped in fields:
        col = cols[k]
        groups = collections.defaultdict(list)
        for blk in bad_cols.get(col, ()):
            for s in blocks[blk]:
                if s not in R.dead:
                    groups[tuple(v for n, v in enumerate(vals[s]) if n not in dropped)].append(s)
        for g in groups.values():
            bad = [s for s in g if _copy_field_bad(col, vals[s][k])
                   and (len(dropped) == 1 or (_squash(vals[s][k]) in NAMED_MALFORMED_APNS and vals[s][dropped[1]] == vals[s][k]))]
            intact = [s for s in g if not _copy_field_bad(col, vals[s][k])]
            if not bad or not intact:
                continue
            if len({vals[s][k] for s in intact}) > 1:
                _mark_undet(R, bad, "G_COPY_MULTIPLE_INTACT")
                continue
            for s in bad:
                R.typos.append({"src": s, "survivor": intact[0], "column": col, "value": vals[s][k]})
                _kill_row(R, s, "copy_field", intact[0])
                R.set_row(s, "deduplicated", "copy_field", intact[0], "possible_typo:" + col)


def _unit_naming(R, row):
    """P5 (and C6-3, C6-14): a row names a unit for R3 when it has a usable permit (a project number is not one; an id in
    PROJECT_NAME that is no project number is) or a street address with a house number."""
    p = row_parsed(row)
    trk, prj = effective_tokens(row, R.ctx)  # C6-14: a PROJECT_NAME id that is no project number counts as a usable permit
    return bool(trk or prj) or (p is not None and p["nums"][0] != "@")


def _p5_rows(R, alive):
    groups = collections.defaultdict(list)
    for r in alive:
        groups[tuple(r.get(c, "") for c in R.cols)].append(r["src"])
    for g in groups.values():
        if len(g) < 2:
            continue
        first = R.rows[g[0]]
        # C6-3: a project number (R2a) is not a usable permit, so it does not name a unit for R3 either
        labeled = _unit_naming(R, first)
        if not labeled:  # R3 exception: one unit per row, flagged
            for s in g:
                R.flag_row(s, "unlabeled_identical_row")
            continue
        surv = next((s for s in g if _coord_recurs(R, s)), g[0])
        for s in g:
            if s != surv:
                _kill_row(R, s, "identical_row", surv)
    _p5_copies(R, alive)
    pairs = sorted((i, j) for (i, j), rel in R.rel.items()
                   if rel.verdict == "SAME" and R.rows[i]["YEAR"] == R.rows[j]["YEAR"])
    for i, j in pairs:
        if i in R.dead or j in R.dead or R.row_out.get(i, {}).get("outcome") == "undetermined" \
                or R.row_out.get(j, {}).get("outcome") == "undetermined":
            continue
        _same_filing_pair(R, i, j)


# --------------------------------------------------------------------------------------------
# P6 cell level: the ordered rule table (first match fires)
# --------------------------------------------------------------------------------------------

class _X:
    pass


def _live_dated(R, srcs, stage):
    out = []
    for s in srcs:
        c = R.cell_at.get((s, stage))
        if c is not None and c.status == "live" and not c.undated:
            out.append(c)
    return out


def _unit_ctx(R, c, cache):
    k = c.key()
    x = cache.get(k)
    if x is not None:
        return x
    x = _X()
    cache[k] = x
    members = R.members[R.cluster[c.src]]
    near_src = set(R.near.get(c.src, ()))
    if not hasattr(R, "_cut_by_stage"):
        R._cut_by_stage = collections.defaultdict(set)
        R._adj_all = collections.defaultdict(set)
        for (i, j, st) in R.stage_ordinary:
            if (i, j) in R.same_links:
                R._cut_by_stage[st].add((i, j))
    cut = R._cut_by_stage.get(c.stage, ())
    if cut:  # only the cut links inside this record's unit matter
        mset = set(members)
        cut = {e for e in cut if e[0] in mset}
    if cut:
        # C6-23: a link that rests on a one-unit entry for another stage is the pair's ordinary relation at this stage; the unit is the
        # records connected by the links that remain (a chain through a record with no cell at the stage still joins)
        adj = collections.defaultdict(set)
        for i, j in R.same_links:
            if (i, j) in cut and R.stage_ordinary[(i, j, c.stage)].verdict != "SAME":
                continue
            adj[i].add(j)
            adj[j].add(i)
        seen, todo = {c.src}, [c.src]
        while todo:
            for v in adj[todo.pop()]:
                if v not in seen:
                    seen.add(v)
                    todo.append(v)
        for (i, j) in cut:
            ordv = R.stage_ordinary[(i, j, c.stage)]
            if ordv.verdict == "NEAR" and not ordv.evidence and ordv.components["address"] != "unit_ne":
                for a_, b_ in ((i, j), (j, i)):
                    if a_ in seen:
                        near_src.add(b_)
        members = sorted(seen)
    # C6-6: P6's same-unit rules never act between a project row (count above 1) and a count-1 row; R7 relates them.
    # same-filing rows whose counts differ while the dates agree are separate entries (conventions after T0f): no same-unit rule
    # acts between them
    related = lambda o: o is c or not (((c.count > 1) != (o.count > 1) and 1 in (c.count, o.count))
                                       or (min(c.src, o.src), max(c.src, o.src), c.stage) in R.separate)
    x.cluster_cells = [o for o in _live_dated(R, members, c.stage) if related(o)]
    x.near_cells = [o for o in _live_dated(R, near_src - set(members), c.stage) if related(o)]
    same = [o for o in x.cluster_cells + x.near_cells if o is not c]
    x.inyear = [o for o in same if o.dyear == o.fyear]
    x.owners = [o for o in x.inyear if o.fyear != c.fyear]
    x.undet_cells = [o for o in (R.cell_at.get((s, c.stage)) for s in members)
                     if o is not None and o is not c and o.status == "undet" and not o.undated]
    x.dated_any = [o for s in list(members) + list(R.near.get(c.src, ()))
                   for o in [R.cell_at.get((s, c.stage))]
                   if o is not None and not o.undated and o.out != "removed" and o is not c]
    return x


def _offyear_group(R, c, x, cache):
    return [o for o in x.cluster_cells
            if o.dyear != o.fyear and not _unit_ctx(R, o, cache).owners]


def _same_val(a, b):
    return (a.cdate, a.count) == (b.cdate, b.count)


def _rule_undated(R, c, x, cache):  # RULE undated
    if not c.undated:
        return None
    twins = [o for o in x.dated_any if o.count == c.count and o.fyear != c.fyear]
    if twins:
        return ("dedup", None, "undated_copy", "", [], twins[0].src)
    return ("keep", c.fyear, "undated", "", ["undated_counted_in_filing_year"], None)


def _rule_in_year_owner(R, c, x, cache):  # RULE in_year_owner
    if c.dyear != c.fyear:
        return None
    flags = []
    if any(o.fyear != c.fyear and not _same_val(o, c) for o in x.inyear):
        flags = ["several_in_year_owners"]
    return ("keep", c.dyear, "in_year_owner", "", flags, None)


def _rule_owned_elsewhere(R, c, x, cache):  # RULE owned_elsewhere
    own = [o for o in x.owners if _same_val(o, c)]
    return ("blank", None, "owned_elsewhere", "", [], own[0].src) if own else None


def _rule_conflict_with_in_year_owner(R, c, x, cache):  # RULE conflict_with_in_year_owner
    diff = [o for o in x.owners if not _same_val(o, c)]
    return ("blank", None, "conflict_with_in_year_owner", "", [], diff[0].src) if diff else None


def _rule_conflict_all_off_year(R, c, x, cache):  # RULE conflict_all_off_year
    grp = _offyear_group(R, c, x, cache)
    if c not in grp or len({(o.cdate, o.count) for o in grp}) < 2:
        return None
    # A same-filing conflict is one unit counted once and takes R-2's survivor order (Revision 15): the
    # value the unit's other filings agree with, else the in-year date, else the first copy in file
    # order.  That picks one copy per filing; J1 then chooses among the filings.
    by_filing = collections.defaultdict(list)
    for o in sorted(grp, key=lambda o: o.src):
        by_filing[o.fyear].append(o)
    pick, first_copy = {}, set()
    for fy, cells in by_filing.items():
        if len({(o.cdate, o.count) for o in cells}) == 1:
            pick[fy] = cells[0]
            continue
        agreed = {(o.cdate, o.count) for o in grp if o.fyear != fy}
        pick[fy], used_first = survivor_order([(o, (o.cdate, o.count), o.dyear) for o in cells], agreed, fy)
        if used_first:
            first_copy.add(fy)
    # J1 (Diego): earliest filing's copy if its date year is in the window, else the latest filing's
    # copy if in the window, else none; candidate copies include out-of-window ones.
    earliest = pick[min(pick)]
    latest = pick[max(pick)]
    chosen = earliest if _in_window(earliest.dyear) else (latest if _in_window(latest.dyear) else None)
    if c is chosen:
        if c.fyear in first_copy:
            c.note = (c.note + ";missing_fact=which date is true;source=jurisdiction permit record").strip(";")
        return ("relocate", c.dyear, "conflict_all_off_year", "J1", [], None)
    return ("blank", None, "conflict_all_off_year", "J1", [], chosen.src if chosen else None)


def _rule_out_of_window(R, c, x, cache):  # RULE out_of_window
    if _in_window(c.dyear):
        return None
    return ("blank", None, "out_of_window", "", [], None)


def _blanked_by_rule5(R, o, cache):
    """True when o's own P6 verdict is a rule-5 (J1) blank: such a partner is outside the near group of rule 8."""
    for rid, fn in P6_RULES:
        d = fn(R, o, _unit_ctx(R, o, cache), cache)
        if d is not None:
            return rid == "conflict_all_off_year" and d[0] == "blank"
        if rid == "conflict_all_off_year":
            return False
    return False


def _near_copies(R, c, x, cache):
    return [o for o in x.near_cells if o.dyear != o.fyear and _same_val(o, c) and o.fyear != c.fyear
            and not _blanked_by_rule5(R, o, cache)]


def _rule_stale_carrier(R, c, x, cache):  # RULE stale_carrier
    same = [o for o in _offyear_group(R, c, x, cache) if _same_val(o, c) and not (R.row_out.get(o.src, {}).get("flags", set()) & {"unlabeled_identical_row", "same_filing_count_differs"})]
    if c not in same or len(same) < 2:  # P6 rule 7: the same value in two or more off-year records, also within one filing
        return None
    # One unit counts once: when NEAR copies of the same value join the group (a mixed SAME/NEAR group), the earliest
    # filing's copy over all of them relocates.
    surv = min(same + _near_copies(R, c, x, cache), key=lambda o: (o.fyear, o.src))
    if c is surv:
        return ("relocate", c.dyear, "stale_carrier", "", [], None)
    return ("blank", None, "stale_carrier", "", [], surv.src)  # the rest are blanked, also later copies in the earliest filing


def _rule_near_unit_copy(R, c, x, cache):  # RULE near_unit_copy
    near = _near_copies(R, c, x, cache)
    if not near:
        return None
    # Revision 15: two off-year copies of a NEAR pair: the earliest filing's copy relocates to its date
    # year, the rest are blanked, as rule 7 does for SAME pairs (ties: first in file order).
    surv = min(near + [c], key=lambda o: (o.fyear, o.src))
    if c is surv:
        return ("relocate", c.dyear, "near_unit_copy", "", [], None)
    return ("blank", None, "near_unit_copy", "", [], surv.src)


def _rule_only_record(R, c, x, cache):  # RULE only_record
    return ("relocate", c.dyear, "only_record", "", [], None)


P6_RULES = [
    ("undated", _rule_undated),
    ("in_year_owner", _rule_in_year_owner),
    ("owned_elsewhere", _rule_owned_elsewhere),
    ("conflict_with_in_year_owner", _rule_conflict_with_in_year_owner),
    ("conflict_all_off_year", _rule_conflict_all_off_year),
    ("out_of_window", _rule_out_of_window),
    ("stale_carrier", _rule_stale_carrier),
    ("near_unit_copy", _rule_near_unit_copy),
    ("only_record", _rule_only_record),
]


def _p6_cells(R):
    cache = {}
    live = [c for c in R.cells if c.status == "live"]
    decisions = []
    inherited = []
    for c in live:
        x = _unit_ctx(R, c, cache)
        if x.undet_cells:
            # the cell's outcome depends on a cell whose own outcome is undetermined
            inherited.append((c, x.undet_cells[0]))
            continue
        for rid, fn in P6_RULES:
            d = fn(R, c, x, cache)
            if d is not None:
                decisions.append((c, d))
                break
        else:
            raise AssertionError("cell matches no rule: %r" % (c.key(),))
    for c, (action, dest, rule, note, flags, related) in decisions:
        c.status = "settled"
        c.rule, c.note, c.related, c.dest = rule, (c.note + ";" + note).strip(";") if note else c.note, related, dest
        c.flags.extend(f for f in flags if f not in c.flags)
        c.out = {"keep": "kept", "relocate": "relocated", "blank": "blanked", "dedup": "deduplicated"}[action]
    for c, dep in inherited:
        for g in R.undet_groups:
            if dep.key() in g["cells"]:
                c.status, c.gap = "undet", g["gap"]
                g["cells"].append(c.key())
                g["stage_units"] = _group_units([R.cell_at[k] for k in g["cells"]])
                break


# --------------------------------------------------------------------------------------------
# P7 granularity (R7)
# --------------------------------------------------------------------------------------------

# READING_RANGE_MEMBERSHIP (proposal T5-5; the openspec names "address-range membership" without a
# definition): `661-685 S KINNEY WAY` holds every house number from 661 to 685; `12&14 Main St` and
# `12/14 Main St` hold 12 and 14 only; a plain address holds its own number.  Two addresses on one street
# (same street name, suffixes not in conflict) link when a number of one is held by the other's range or list
# and at least one of the two is a range or list.
def _held_numbers(raw, mh=False):
    """-> (street core, suffix, number test, is_multi) or None."""
    p = parse_address(raw or "", mh)
    if p is None:
        return None
    nums = [_num_value(n) for n in p.get("all_nums", p["nums"]) if re.match(r"^\d", n)]
    if not nums:
        return None
    m = re.match(r"^\s*(%s)\s*-\s*(%s)" % (_HNUM, _HNUM_OR_FRACTION), (raw or "").upper())
    if m and len(nums) >= 2:
        lo, hi = sorted((nums[0], nums[1]))
        return p["core"], p["suffix"], (lambda n, lo=lo, hi=hi: lo <= n <= hi), True
    return p["core"], p["suffix"], (lambda n, s=frozenset(nums): n in s), len(nums) > 1


def _dir_compatible(da, db):
    """Convention 13: the same street when the directionals are equal or one side has none (`pre`); different ones differ."""
    return not (da and db and da != db)


def _street_dir(row, ctx=None):
    """The directionals of a row's street name (convention 13: part of the street name, so part of `the same street name`);
    convention 20: a lone trailing N/S/E/W is a unit letter, not a directional, where the census says so."""
    p = _effective_parse(row, ctx)
    return () if p is None else p["dir"]


def _range_linked(a, b, mha=False, mhb=False, dira=None, dirb=None):
    pa, pb = parse_address(a or "", mha), parse_address(b or "", mhb)
    if pa is None or pb is None or not _dir_compatible(pa["dir"] if dira is None else dira, pb["dir"] if dirb is None else dirb):
        return False
    ha, hb = _held_numbers(a, mha), _held_numbers(b, mhb)
    if ha is None or hb is None or not (ha[3] or hb[3]) or ha[0] != hb[0]:
        return False
    if ha[1] and hb[1] and ha[1] != hb[1]:
        return False
    na = [_num_value(n) for n in (pa.get("all_nums") or pa["nums"])]
    nb = [_num_value(n) for n in (pb.get("all_nums") or pb["nums"])]
    return any(ha[2](n) for n in nb) or any(hb[2](n) for n in na)


def _project_keys(R, r):
    """Project numbers (R2a) a record holds.  READING_PN_ACROSS_FILINGS: a token is a project number when
    it is one in any filing of the record's jurisdiction, so a project row in a filing that
    shows the number at one address still links to the unit rows of the filing that shows it at several
    (the project row of T5-1 is one record; it can never show the number on two addresses itself)."""
    trk, prj = _view(r)
    pn = R.project_keys_by_j.get(r["JURIS_NAME"], {})
    return {q["text"] for t in trk + prj for q in _matching_pn(t, pn, R.ctx, r["JURIS_NAME"])}


def _p7_granularity(R, mode):
    """R7 across filings (openspec rulings table, R7 row).  Link: a shared project number, equal
    PROJECT_NAME, a shared parcel corroborated by a second key (project name, project number, or the
    same street name), or address-range membership; the reconcile entries also link.  Precondition: R7
    applies only when a project row (count above 1) exists at that stage and date.  mode "off" skips P7
    (P5/P6 fixtures); mode "on" applies it."""
    if mode == "off":
        return
    counted = [c for c in R.cells if c.status == "settled" and c.out in ("kept", "relocated")]
    R.project_keys_by_j = {}
    for (juris, _year), index in R.ctx.project_numbers.items():
        R.project_keys_by_j[juris] = index
    # C6-4 (C6 settlement, 2026-11-29): R7's links join cells of one event, the same jurisdiction, county, stage
    # and date ("Rows at a different stage never collide. The same stage on a different date is a separate
    # event"); a record that holds other stages or dates connects no two cells.
    events = collections.defaultdict(list)
    for c in counted:
        r = R.rows[c.src]
        events[(r["JURIS_NAME"], r["CNTY_NAME"], c.stage, c.date)].append(c)
    for cells in events.values():
        _p7_event(R, cells)


def _p7_event(R, counted):
    """R7 on the counted cells of one event (see `_p7_granularity`)."""
    recs = sorted({c.src for c in counted})
    parent = {s: s for s in recs}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        if a in parent and b in parent:
            parent[find(a)] = find(b)

    blocks = collections.defaultdict(list)
    for s in recs:
        r = R.rows[s]
        jc = (r["JURIS_NAME"], r["CNTY_NAME"])
        name = _squash(r.get("PROJECT_NAME", "")).upper()
        if name and not item1_missing("PROJECT_NAME", name):  # C6-7
            blocks[("N", jc, name)].append(s)
        for k in _project_keys(R, r):
            blocks[("T", jc, k)].append(s)
        for col in ("APN", "PRIOR_APN"):  # C6-10: a record's parcel values; item 4(A): `...000` suffix tolerated
            st, dg = _apn_state(r.get(col, ""))
            if st == "ok":
                for key_ in {dg, dg[:-3] if dg.endswith("000") and len(dg) > 3 else dg}:
                    if s not in blocks[("A", jc, key_)]:
                        blocks[("A", jc, key_)].append(s)
        ak = _row_key(r)
        if ak is not None:
            blocks[("R", jc, ak[1])].append(s)
    for key, members in blocks.items():
        if len(members) < 2:
            continue
        if key[0] in ("N", "T"):
            for m in members[1:]:
                union(members[0], m)
        elif key[0] == "R":  # address-range membership
            for x in range(len(members)):
                for y in range(x + 1, len(members)):
                    if _range_linked(row_address(R.rows[members[x]]), row_address(R.rows[members[y]]),
                                     _is_mh(R.rows[members[x]]), _is_mh(R.rows[members[y]]),
                                     _street_dir(R.rows[members[x]], R.ctx), _street_dir(R.rows[members[y]], R.ctx)):
                        union(members[x], members[y])
        else:  # parcel: needs one corroborating key (same project name, shared project number, same street name)
            for x in range(len(members)):
                for y in range(x + 1, len(members)):
                    a, b = R.rows[members[x]], R.rows[members[y]]
                    ka, kb = _row_key(a), _row_key(b)
                    same_street = ka is not None and kb is not None and ka[1] == kb[1] and _dir_compatible(_street_dir(a, R.ctx), _street_dir(b, R.ctx))
                    same_name = _squash(a.get("PROJECT_NAME", "")).upper() == _squash(b.get("PROJECT_NAME", "")).upper() \
                        and not item1_missing("PROJECT_NAME", a.get("PROJECT_NAME", ""))
                    if same_street or same_name or (_project_keys(R, a) & _project_keys(R, b)):
                        union(members[x], members[y])
    for (i, j) in R.reconcile:
        union(i, j)
    ev = collections.defaultdict(list)
    for c in counted:
        ev[(find(c.src), c.stage, c.date)].append(c)
    for (root, stage, date), cells in ev.items():
        by_fil = collections.defaultdict(list)
        for c in cells:
            by_fil[c.fyear].append(c)
        if len(by_fil) < 2:
            continue
        if not any(c.count > 1 for c in cells):  # precondition: a project row exists
            continue
        srcs = {c.src for c in cells}
        # C6-20: R7 does not merge project rows (count above 1); only identity relates them.  A per-case `project_unit_reconcile` entry
        # overrides it and routes its pair to R7 (Revision 113).
        if sum(1 for c in cells if c.count > 1) > 1 and not any(i in srcs and j in srcs for i, j in R.reconcile):
            continue
        totals = {f: sum(c.count for c in cs) for f, cs in by_fil.items()}
        best = max(totals.values())
        tied = [f for f, t in totals.items() if t == best]
        win = next((f for f in tied if any(c.dyear == c.fyear for c in by_fil[f])), min(tied))
        for f, cs in by_fil.items():
            if f == win:
                continue
            for c in cs:
                c.out, c.rule, c.related = "blanked", "granularity_subset", by_fil[win][0].src
        # C6-5 (C6 settlement, 2026-11-29): R7's unit rows are the count-1 rows and a project total is the sum of a
        # filing's rows with count above 1.  The flag fires when the winner's count-1 rows sum to more than another
        # filing's project total (strictly: a tie is not "above").
        unit_sum = sum(c.count for c in by_fil[win])  # C6-20 leaves at most one project row in an event: a winner holding it has no other filing's project total
        if any(unit_sum > sum(c.count for c in cs if c.count > 1) > 0 for g, cs in by_fil.items() if g != win):
            for c in by_fil[win]:
                c.flags.append("granularity_unit_sum_exceeds_project")


# --------------------------------------------------------------------------------------------
# P8 rows, outcomes, totals
# --------------------------------------------------------------------------------------------

def _p8_rows(R):
    by_row = collections.defaultdict(list)
    for c in R.cells:
        by_row[c.src].append(c)
    for src in R.rows:
        if src in R.dead:
            continue
        cells = by_row.get(src, [])
        if any(c.status == "settled" and c.out == "kept" for c in cells):
            continue
        undet = next((c for c in cells if c.status == "undet"), None)
        if undet is not None:
            R.set_row(src, "undetermined", undet.gap)
        elif R.row_out.get(src, {}).get("outcome") != "undetermined":
            R.set_row(src, "removed", "no_counted_stage")


def _p6_concat_flags(R):
    """C6-17: a row whose NOTES were concatenated under J2's merge ruling (a `one_unit_concat_notes` entry) is flagged
    `one_unit_concat_notes` at row level only: the row of the surviving cell of the matched stage."""
    for (i, j), rel in R.rel.items():
        for stage, verdict in rel.entries.items():
            for s in (i, j):
                c = R.cell_at.get((s, stage))
                if c is None or c.status != "settled" or c.out not in ("kept", "relocated"):
                    continue
                if verdict == "one_unit_concat_notes":
                    R.flag_row(s, "one_unit_concat_notes")  # row level only (C6-17)
                elif verdict == "two_units" and "two_units" not in c.flags:
                    c.flags.append("two_units")  # C6-17, T4-15(b): a pair kept separate by a per-case verdict is flagged


def run(rows, disamb=None, date_corrections=(), p7_mode="on", strict_dates=True):
    rows = [dict(r) for r in rows]  # the date interpretation marks a row; the caller's rows stay as they were
    R = Result(rows)
    alive = _p2_gate(R)
    _p2b_interpret(R, alive, date_corrections, strict_dates)
    _p3_cells(R, alive)
    _p4_relations(R, alive, disamb)
    _p5_rows(R, alive)
    _p6_cells(R)
    _p6_duplicate_entries(R)
    _p6_concat_flags(R)
    _p7_granularity(R, p7_mode)
    _p8_rows(R)
    return R


def cell_outcome(c):
    if c.status == "undet":
        return "undetermined:" + c.gap
    if c.out == "relocated":
        return "relocated:%d" % c.dest
    if c.out == "kept" and c.flags:
        return "flagged:" + "+".join(c.flags)
    return c.out


def counted_units(R):
    """-> (Counter {(year, stage): units counted}, [undetermined group records])."""
    cnt = collections.Counter()
    for c in R.cells:
        if c.status == "settled" and c.out in ("kept", "relocated"):
            cnt[(c.dest, c.stage)] += c.count
    return cnt, R.undet_groups


def outcome_records(R):
    rows = []
    for src in sorted(R.rows):
        ro = R.row_out.get(src, {"outcome": "kept", "rule": "", "related": None, "flags": set(), "note": ""})
        out = ro["outcome"]
        if out == "kept" and ro["flags"]:
            out = "flagged:" + "+".join(sorted(ro["flags"]))
        elif out in ("removed", "deduplicated", "undetermined"):
            pass
        rows.append({"src": src, "stage": "", "level": "row", "outcome": out, "units": "",
                     "date_year": "", "destination_year": "", "rule": ro["rule"],
                     "related_src": "" if ro["related"] is None else ro["related"],
                     "flags": "+".join(sorted(ro["flags"])), "gap": ro["rule"] if out.startswith("undetermined") else "",
                     "note": ro["note"]})
    for c in R.cells:
        rows.append({"src": c.src, "stage": c.stage, "level": "cell", "outcome": cell_outcome(c),
                     "units": c.count, "date_year": "" if c.dyear is None else c.dyear,
                     "destination_year": "" if c.dest is None else c.dest, "rule": c.rule,
                     "related_src": "" if c.related is None else c.related,
                     "flags": "+".join(c.flags), "gap": c.gap, "note": c.note})
    rows.sort(key=lambda r: (r["src"], r["stage"] != "", r["stage"]))
    return rows


OUTCOME_FIELDS = ["src", "stage", "level", "outcome", "units", "date_year", "destination_year",
                  "rule", "related_src", "flags", "gap", "note"]


def write_outcomes(R, path):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=OUTCOME_FIELDS)
        w.writeheader()
        w.writerows(outcome_records(R))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dump", required=True, help="pre-filter dump (69 source columns, optional src)")
    ap.add_argument("--disambiguation", required=True)
    ap.add_argument("--date-corrections", required=True)
    ap.add_argument("--out", required=True, help="reference_outcomes.csv")
    ap.add_argument("--p7", choices=("on", "off"), default="on")
    args = ap.parse_args(argv)
    with open(args.date_corrections, encoding="utf-8") as fh:
        corrections = json.load(fh)
    R = run(load_frame(args.dump), load_disambiguation(args.disambiguation), corrections, args.p7)
    write_outcomes(R, args.out)
    cnt, und = counted_units(R)
    print("rows %d cells %d undetermined_groups %d counted_units %d" % (len(R.rows), len(R.cells), len(und), sum(cnt.values())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
