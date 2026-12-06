"""Shared APR data preparation used by maps and the archived charts. It reads the cleaned CSV the cleaning script
wrote; it never runs the cleaning itself."""
from pathlib import Path

import numpy as np
import pandas as pd

_DATA_ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = _DATA_ROOT / "tablea2_cleaned_parsefilter_repair.csv"

UNIT_CAT_CODES_TOP_TO_BOTTOM = ['SFD', 'SFA', 'MH', 'ADU', '2 to 4', '5+']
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

    columns: the frame's columns; every named column must be among them (the cleaned 69-column export has all).
    stage: '' (entitlement), 'BP', or 'CO'  -- ONE convention (bare; separator added here).
    tier : 'VLOW' | 'LOW' | 'MOD' | 'ABOVE_MOD'.
    part : 'all' -> the tier's stage column(s) to SUM (DR+NDR, or the single column for
                    ABOVE_MOD, which has no DR/NDR split);
           'dr'/'ndr' -> the single DR or NDR column (DR/NDR tiers only).
    Always returns a LIST of column names, so every caller uniformly sums it -- no is_single branch.
    """
    p = f'{stage}_' if stage else ''
    if tier == 'ABOVE_MOD':  return [f'{p}ABOVE_MOD_INCOME']      # single, no DR/NDR
    tiers = VLI_PLUS_FOLD if tier == 'VLOW' else (tier,)
    parts = (part,) if part in ('dr', 'ndr') else ('dr', 'ndr')
    names = [f'{p}{name}_INCOME_{restriction.upper()}' for name in tiers for restriction in parts]
    missing = [name for name in names if name not in columns]
    if missing:
        raise ValueError('cleaned CSV lacks income columns: ' + ', '.join(missing))
    return names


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
    if not data_path.exists():
        raise FileNotFoundError(f"{data_path} not found: run python3 data-cleanup/tablea2_parsefilter_repair.py first")
    print(f"Loading: {data_path}")
    header = pd.read_csv(data_path, nrows=0).columns
    df = pd.read_csv(data_path, usecols=map_input_columns(header), low_memory=False)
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
    return df, years
def _derive_tenure_flags(df):
    df['TENURE_CLEAN'] = df['TENURE'].astype(str).str.strip().str.upper()
    df['is_owner'] = df['TENURE_CLEAN'].isin(['OWNER', 'O'])
    df['is_rental'] = df['TENURE_CLEAN'].isin(['RENTER', 'R', 'RENTAL'])
    return df
def _derive_dr_type_flags(df):
    df['DR_TYPE_STR'] = df['DR_TYPE'].astype(str).str.upper()
    df['has_db'] = df['DR_TYPE_STR'].str.contains('DB', na=False)
    df['has_inc_only'] = df['DR_TYPE_STR'].str.contains('INC', na=False) & ~df['has_db']
    mfh_mask = df['UNIT_CAT'].astype(str).str.strip() == '5+'
    return df, mfh_mask
