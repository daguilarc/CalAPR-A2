"""Class-wide behavioral properties replacing the named retired examples."""
from decimal import Decimal, InvalidOperation
import importlib.util
import re
from pathlib import Path
import unittest

import pandas as pd
from hypothesis import example, given, settings, strategies as st

REPO = Path(__file__).resolve().parents[1]
CLEANER_PATH = REPO / "data-cleanup" / "tablea2_parsefilter_repair.py"
spec = importlib.util.spec_from_file_location("hypothesis_cleaner", CLEANER_PATH)
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)

APR_DATA_PATH = REPO / "data-cleanup" / "apr_data.py"
apr_spec = importlib.util.spec_from_file_location("hypothesis_apr_data", APR_DATA_PATH)
apr_data = importlib.util.module_from_spec(apr_spec)
apr_spec.loader.exec_module(apr_data)

COUNT_COLUMNS = (*cleaner.PHASE_APR_COLS, "DEM_DES_UNITS")
COUNT_TEXT = st.one_of(
    st.integers(min_value=-(2**70), max_value=2**70).map(str),
    st.text(alphabet="0123456789+-._eEabcNA n/", min_size=0, max_size=18),
)


def permit_row(**overrides):
    values = {
        "JURIS_NAME": "Town", "CNTY_NAME": "Alameda", "YEAR": "2024", "APN": "A1",
        "STREET_ADDRESS": "1 Main St", "PROJECT_NAME": "Project", "JURS_TRACKING_ID": "PMT-3201619",
        "UNIT_CAT": "SFD", "TENURE": "Owner", "BP_ISSUE_DT1": "2024-03-05",
        "NO_BUILDING_PERMITS": "1",
    }
    return {**values, **overrides}


class DedupProperties(unittest.TestCase):
    @settings(max_examples=20, deadline=None, derandomize=True)
    @given(named=st.booleans(), count=st.integers(min_value=1, max_value=30))
    @example(named=True, count=1)
    @example(named=False, count=1)
    def test_dedup_key_matches_every_column_with_numeric_text_and_blank_rules(self, named, count):
        """Exact named copies count once and exact unlabeled rows both count."""
        row = permit_row(NO_BUILDING_PERMITS=str(count))
        if not named:
            row.update(JURS_TRACKING_ID="", STREET_ADDRESS="")
        kept, (verification, _) = cleaner.apply_stage_rules(pd.DataFrame([row, row]))
        self.assertEqual(sum(map(int, kept["NO_BUILDING_PERMITS"])), count if named else 2 * count)
        actions = [entry["action"] for entry in verification]
        self.assertEqual(actions.count("row_deduplicated"), int(named))

    @settings(max_examples=25, deadline=None, derandomize=True)
    @given(blank_id=st.sampled_from(("", "N/A")), changed=st.booleans(),
           field=st.sampled_from(("BP_ISSUE_DT1", "PROJECT_NAME", "TENURE")))
    @example(blank_id="", changed=False, field="PROJECT_NAME")
    @example(blank_id="", changed=True, field="BP_ISSUE_DT1")
    def test_blank_identifier_copy_rule_preserves_exact_and_different_rows(self, blank_id, changed, field):
        """A blank or missing-token tracking ID is a copy only when the filed non-geocoder cells agree."""
        left = permit_row(JURS_TRACKING_ID=blank_id, LATITUDE="33.7")
        right = permit_row(LATITUDE="33.8")
        if changed:
            right[field] = {"BP_ISSUE_DT1": "2024-04-06", "PROJECT_NAME": "Alternate", "TENURE": "Renter"}[field]
        kept, (verification, _) = cleaner.apply_stage_rules(pd.DataFrame([left, right]))
        copy = not changed  # C6-1 (reworded 2026-11-29): `N/A` is as missing as blank
        self.assertEqual(len(kept), 1 if copy else 2)
        self.assertEqual([entry["src"] for entry in verification if entry["rule"] == "blank_id_copy"],
                         [1] if copy else [])
        if copy:
            self.assertEqual(kept["JURS_TRACKING_ID"].tolist(), ["PMT-3201619"])


class YearProperties(unittest.TestCase):
    @settings(max_examples=30, deadline=None, derandomize=True)
    @given(year=st.integers(min_value=0, max_value=9999), month=st.integers(0, 99), day=st.integers(0, 99),
           style=st.sampled_from(("iso", "us")))
    @example(year=2024, month=1, day=2, style="iso")
    @example(year=2024, month=1, day=2, style="us")
    def test_supported_date_year_shapes(self, year, month, day, style):
        """Failure caught: year extraction stops recognizing the supported ISO or US date shape; Diego publishes year-filtered rows."""
        value = (f"{year:04d}-{month:02d}-{day:02d}" if style == "iso"
                 else f"{month}/{day}/{year:04d}")
        self.assertEqual(cleaner.extract_year_from_date(value), year)

    @settings(max_examples=35, deadline=None, derandomize=True)
    @given(year=st.integers(min_value=-1000, max_value=9999))
    @example(year=2018)
    @example(year=2025)
    @example(year=2026)
    @example(year=-1000)
    def test_valid_year_filter_retains_only_configured_years(self, year):
        """Failure caught: YEAR filtering retains an unsupported year or drops a supported year; Diego publishes the cleaned CSV."""
        frame = pd.DataFrame([permit_row(YEAR=str(year), BP_ISSUE_DT1="2024-03-05")])
        clean, (verification, _) = cleaner.apply_stage_rules(frame)
        if year in cleaner.VALID_YEARS:
            self.assertEqual(list(map(str, clean["YEAR"])), ["2024"])
            self.assertNotIn("invalid_filing_year", [entry["rule"] for entry in verification])
        else:
            self.assertTrue(clean.empty)
            self.assertEqual([(r["filing_year"], r["rule"]) for r in verification],
                             [(str(year), "invalid_filing_year")])


class WholeNumberProperties(unittest.TestCase):
    @settings(max_examples=45, deadline=None, derandomize=True)
    @given(number=st.one_of(
        st.decimals(min_value=Decimal("-1e25"), max_value=Decimal("1e25"), places=4),
        st.sampled_from((Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"))),
    ))
    @example(number=Decimal("NaN"))
    @example(number=Decimal("Infinity"))
    @example(number=Decimal("-Infinity"))
    @example(number=Decimal("3"))
    @example(number=Decimal("3.0"))
    @example(number=Decimal("-2"))
    @example(number=Decimal("0"))
    @example(number=Decimal("3.5"))
    def test_finite_integral_predicate(self, number):
        """Failure caught: a fractional or non-finite number is treated as an integral count; Diego publishes repaired counts."""
        self.assertIs(cleaner._is_finite_integral(number), number.is_finite() and number == number.to_integral_value())

    @settings(max_examples=50, deadline=None, derandomize=True)
    @given(value=st.one_of(COUNT_TEXT, st.sampled_from(("  ", "1_000", "١٢٣", "N/A", "None", "nan", "NULL"))))
    @example(value="")
    @example(value="  ")
    @example(value="3")
    @example(value=" 3 ")
    @example(value="3.0")
    @example(value="-2")
    @example(value="None")
    @example(value="nan")
    @example(value="N/A")
    @example(value="NA")
    @example(value="NULL")
    @example(value="null")
    @example(value="1_000")
    @example(value="١٢٣")
    @example(value="3.5")
    @example(value="Infinity")
    @example(value=str(2**63 - 1))
    @example(value=str(2**63))
    @example(value=str(-(2**63)))
    @example(value=str(-(2**63) - 1))
    @example(value="99999999999999999999")
    @example(value="1e30")
    @example(value="9.3e18")
    @example(value="1e3")
    def test_int64_token_contract_and_exact_range(self, value):
        """Failure caught: mapped count text is wrongly accepted, rounded or rejected at int64 boundaries; Diego publishes repaired counts."""
        text = value.strip()
        if not text:
            want = pd.NA
        elif re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", text, flags=re.ASCII):
            try:
                number = Decimal(text)
            except InvalidOperation:
                number = Decimal("NaN")
            want = (int(number) if number.is_finite() and number == number.to_integral_value()
                    and -(2**63) <= number < 2**63 else None)
        else:
            want = None
        got = cleaner._int64_value(value)
        if want is pd.NA:
            self.assertIs(got, pd.NA)
        else:
            self.assertEqual(got, want)


class VliPlusProperties(unittest.TestCase):
    TIERS = ("VLOW", "EXTREMELY_LOW", "ACUTELY_LOW")  # Diego's 2026-11-19 ruling in apr_data.py.
    STAGES = ("", "BP", "CO")
    PARTS = ("all", "dr", "ndr")

    @settings(max_examples=45, deadline=None, derandomize=True)
    @given(stage=st.sampled_from(STAGES), part=st.sampled_from(PARTS),
           present=st.lists(st.booleans(), min_size=6, max_size=6))
    @example(stage="", part="all", present=[True, True, True, True, True, True])
    @example(stage="", part="dr", present=[True, True, True, True, True, True])
    @example(stage="", part="ndr", present=[True, True, True, True, True, True])
    @example(stage="BP", part="all", present=[True, True, True, True, True, True])
    @example(stage="BP", part="dr", present=[True, True, True, True, True, True])
    @example(stage="BP", part="ndr", present=[True, True, True, True, True, True])
    @example(stage="CO", part="all", present=[True, True, True, True, True, True])
    @example(stage="CO", part="dr", present=[True, True, True, True, True, True])
    @example(stage="CO", part="ndr", present=[True, True, True, True, True, True])
    def test_vli_plus_fold_returns_present_tiers_in_tier_and_part_order(self, stage, part, present):
        """Failure caught: VLI+ totals omit, reorder or mix stage/part columns; Diego publishes complete income totals."""
        suffixes = ("INCOME_DR", "INCOME_NDR")
        candidates = [f"{stage + '_' if stage else ''}{tier}_{suffix}"
                      for tier in self.TIERS for suffix in suffixes]
        columns = [name for name, keep in zip(candidates, present) if keep]
        columns.reverse()  # Header order differs intentionally from the ruled fold order.
        if part == "all":
            selected_parts = suffixes
        else:
            selected_parts = (f"INCOME_{part.upper()}",)
        expected = [f"{stage + '_' if stage else ''}{tier}_{suffix}"
                    for tier in self.TIERS for suffix in selected_parts
                    if f"{stage + '_' if stage else ''}{tier}_{suffix}" in columns]
        self.assertEqual(apr_data.VLI_PLUS_FOLD, self.TIERS)
        self.assertEqual(apr_data.income_col_names(columns, stage, "VLOW", part), expected)


if __name__ == "__main__":
    unittest.main()
