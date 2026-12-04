"""Shared APR data preparation used by maps and the archived charts."""
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_DATA_ROOT = Path(__file__).resolve().parents[1]
_CLEANUP_DIR = _DATA_ROOT / "data-cleanup"
DATA_PATH = _DATA_ROOT / "tablea2_cleaned_parsefilter_repair.csv"

UNIT_CAT_CODES_TOP_TO_BOTTOM = ['SFD', 'SFA', 'MH', 'ADU', '2 to 4', '5+']
UNIT_CAT_ORDER = list(reversed(UNIT_CAT_CODES_TOP_TO_BOTTOM))
UNIT_CAT_LABELS = {
    'SFD': 'Single Family Detached',
    'SFA': 'Single Family Attached',
    'MH': 'Mobile Home',
    'ADU': 'Accessory dwelling units',
    '2 to 4': 'Two to four units',
    '5+': 'Five or more units',
}
# Ruling by Diego, 2026-11-19: fold ACUTELY_LOW and EXTREMELY_LOW into VLI+ for maps.
VLI_PLUS_FOLD = ('VLOW', 'EXTREMELY_LOW', 'ACUTELY_LOW')
STAGE_METADATA = (
    {'key': 'ENT', 'prefix': '', 'label': 'Entitlements', 'net_column': 'ent_net',
     'chart_label': 'Entitlements', 'singular': 'entitlement'},
    {'key': 'BP', 'prefix': 'BP', 'label': 'Building Permits', 'net_column': 'bp_net',
     'chart_label': 'Building Permits', 'singular': 'building permit'},
    {'key': 'CO', 'prefix': 'CO', 'label': 'Certificates of Occupancy', 'net_column': 'co_net',
     'chart_label': 'Completions', 'singular': 'certificate of occupancy'},
)
STAGES = {stage['key']: stage for stage in STAGE_METADATA}
def to_numeric_safe(series):
    """Convert series to numeric, returning 0 for non-numeric values."""
    return pd.to_numeric(series, errors='coerce').fillna(0)
def income_col_names(columns, stage, tier, part='all'):
    """Canonical income-tier column name(s) for one development stage.

    columns: the frame's available columns; absent optional tiers are omitted.
    stage: '' (entitlement), 'BP', or 'CO'  -- ONE convention (bare; separator added here).
    tier : 'EXTR_LOW' | 'VLOW' | 'LOW' | 'MOD' | 'ABOVE_MOD'.
    part : 'all' -> the tier's stage column(s) to SUM (DR+NDR, or the single column for
                    ELI/ABOVE_MOD which have no DR/NDR split);
           'dr'/'ndr' -> the single DR or NDR column (DR/NDR tiers only).
    Always returns a LIST of column names, so every caller uniformly sums it -- no is_single branch.
    """
    p = f'{stage}_' if stage else ''
    if tier == 'EXTR_LOW':   return [f'{p}EXTR_LOW_INCOME']       # imputed single, no DR/NDR
    if tier == 'ABOVE_MOD':  return [f'{p}ABOVE_MOD_INCOME']      # single, no DR/NDR
    tiers = VLI_PLUS_FOLD if tier == 'VLOW' else (tier,)
    parts = (part,) if part in ('dr', 'ndr') else ('dr', 'ndr')
    return [f'{p}{name}_INCOME_{restriction.upper()}'
            for name in tiers for restriction in parts
            if f'{p}{name}_INCOME_{restriction.upper()}' in columns]


def map_input_columns(columns):
    """Return only source columns read by shared preparation and the map consumer."""
    required = {'YEAR', 'TENURE', 'DR_TYPE', 'UNIT_CAT', 'JURIS_NAME', 'CNTY_NAME',
                'DEM_DES_UNITS', 'NO_BUILDING_PERMITS', 'NO_OTHER_FORMS_OF_READINESS',
                'NO_ENTITLEMENTS'}
    for stage in STAGE_METADATA:
        prefix = stage['prefix']
        for tier, part in (('LOW', 'dr'), ('VLOW', 'dr'), ('MOD', 'dr'),
                           ('VLOW', 'ndr'), ('LOW', 'ndr'), ('MOD', 'ndr'),
                           ('ABOVE_MOD', 'all')):
            required.update(income_col_names(columns, prefix, tier, part))
    return [column for column in columns if column in required]
def _load_and_derive_apr_dataframe(data_path=DATA_PATH):
    data_path = Path(data_path)
    if data_path == DATA_PATH and not data_path.exists():
        sys.path.insert(0, str(_CLEANUP_DIR))
        from tablea2_parsefilter_repair import run_repair
        print(f"{data_path.name} not found -- running parsefilter repair against {_DATA_ROOT}")
        run_repair(base_dir=_DATA_ROOT, output_dir=_DATA_ROOT)
    print(f"Loading: {data_path}")
    header = pd.read_csv(data_path, nrows=0).columns
    df = pd.read_csv(data_path, usecols=map_input_columns(header), low_memory=False)
    df['DEM_DES_UNITS'] = pd.to_numeric(df['DEM_DES_UNITS'], errors='coerce').fillna(0)
    df['YEAR'] = pd.to_numeric(df['YEAR'], errors='coerce')
    print(f"  Rows: {len(df):,}")

    df['YEAR'] = to_numeric_safe(df['YEAR']).astype(int)
    df['NO_BUILDING_PERMITS'] = to_numeric_safe(df['NO_BUILDING_PERMITS'])
    df['NO_OTHER_FORMS_OF_READINESS'] = to_numeric_safe(df['NO_OTHER_FORMS_OF_READINESS'])
    df['DEM_DES_UNITS'] = to_numeric_safe(df['DEM_DES_UNITS'])
    df['NO_ENTITLEMENTS'] = to_numeric_safe(df['NO_ENTITLEMENTS'])

    bp = df['NO_BUILDING_PERMITS']
    co = df['NO_OTHER_FORMS_OF_READINESS']
    ent = df['NO_ENTITLEMENTS']
    dem = df['DEM_DES_UNITS']
    df['dem_bp'] = np.where(bp > 0, dem, 0)
    df['dem_co'] = np.where((bp == 0) & (co > 0), dem, 0)
    df['dem_ent'] = np.where((bp == 0) & (co == 0) & (ent > 0), dem, 0)
    df['bp_net'] = bp - df['dem_bp']
    df['co_net'] = co - df['dem_co']
    df['ent_net'] = ent - df['dem_ent']
    years = sorted(df['YEAR'].unique())
    print(f"  Years: {years}")

    required = {'bp_net', 'co_net', 'ent_net', 'dem_bp', 'dem_co', 'dem_ent'}
    missing = required.difference(df.columns)
    assert not missing, f"Missing derived columns: {sorted(missing)}"
    assert pd.api.types.is_integer_dtype(df['YEAR']), "YEAR must be integer dtype"
    return df, years
def _derive_tenure_flags(df):
    df['TENURE_CLEAN'] = df['TENURE'].astype(str).str.strip().str.upper()
    df['is_owner'] = df['TENURE_CLEAN'].isin(['OWNER', 'O'])
    df['is_rental'] = df['TENURE_CLEAN'].isin(['RENTER', 'R', 'RENTAL'])
    assert not (df['is_owner'] & df['is_rental']).any(), "Rows cannot be both owner and rental"
    return df
def _derive_dr_type_flags(df):
    df['DR_TYPE_STR'] = df['DR_TYPE'].astype(str).str.upper()
    df['has_db'] = df['DR_TYPE_STR'].str.contains('DB', na=False)
    df['has_inc_only'] = df['DR_TYPE_STR'].str.contains('INC', na=False) & ~df['has_db']
    assert not (df['has_db'] & df['has_inc_only']).any(), "Rows cannot be both DB and INC-only"
    mfh_mask = df['UNIT_CAT'].astype(str).str.strip() == '5+'
    return df, mfh_mask
