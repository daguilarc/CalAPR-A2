"""Consumer-import tests (T1): the stage and identity names the consumers read are defined in
`data-cleanup/tablea2_parsefilter_repair.py`. Reader: whoever runs the cleaner, the map build or the
workbook comparison, whose imports must still resolve after the move.

Check: T1-6. The stage definitions themselves are covered by the existing `test_vectorized_repair.py`
(`_date_phase_status` against the per-row reference) and `test_export_2025.py` (`stage_tier_cols`,
`PHASE_APR_COLS`, `STAGE_PREFIXES`, `DATE_COLS`).
"""
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# The names the consumers read from the script (proposal T1).
REEXPORTS = ("VALID_YEARS", "PHASE_APR_COLS", "STAGE_PREFIXES", "stage_tier_cols", "extract_year_from_date",
             "DATE_COLS", "safe_int", "_is_finite_integral", "_per_distinct_value", "_safe_int_array",
             "_cell_values", "_date_phase_status", "_row_date_phase_status", "_norm_id", "_norm_key",
             "_is_missing_token")

PROGRAM = f"""
import importlib.util, sys
sys.path.insert(0, {str(REPO)!r})
import maps.build_maps
for name in ("tablea2_parsefilter_repair", "workbook_rows_missing"):
    spec = importlib.util.spec_from_file_location(name, {str(REPO / "data-cleanup")!r} + "/" + name + ".py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if name == "tablea2_parsefilter_repair":
        missing = [n for n in {REEXPORTS!r} if not hasattr(module, n)]
        assert not missing, missing
print("imports ok")
"""


class FreshInterpreterTests(unittest.TestCase):
    def test_t1_6_consumers_import_from_a_foreign_working_directory(self):
        """T1-6: the cleaner finds its reference files by its own path, not the working directory; a fresh
        interpreter started from `/` imports the cleaner, `maps.build_maps` (repo root on the path) and
        `workbook_rows_missing.py`, and the cleaner defines every name the consumers read."""
        done = subprocess.run([sys.executable, "-I", "-c", PROGRAM], cwd="/", capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "imports ok"), done.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
