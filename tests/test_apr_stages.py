"""Consumer-import test (T1): `maps/build_maps.py`, the one consumer outside the tests, imports the cleaner from a
foreign working directory. Reader: whoever runs the map build, whose import must resolve wherever it starts."""
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PROGRAM = f"""
import sys
sys.path.insert(0, {str(REPO)!r})
import importlib.util, json
import maps.build_maps
spec = importlib.util.spec_from_file_location("foreign_cwd_cleaner", {str(REPO / "data-cleanup" / "tablea2_parsefilter_repair.py")!r})
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)
print(len(cleaner.load_edge_cases()), sum(c["category"] == cleaner.DATE_READING for c in cleaner.load_edge_cases()),
      len(json.loads(cleaner.DICTIONARY_PATH.read_text())["fields"]))
"""


class FreshInterpreterTests(unittest.TestCase):
    def test_t1_6_consumers_import_from_a_foreign_working_directory(self):
        """T1-6: the cleaner finds its reference files by its own path, not the working directory; a fresh
        interpreter started from `/` imports `maps.build_maps` (repo root on the path) and reads the edge cases, the
        date readings (edge cases of their own kind) and the data dictionary through the cleaner."""
        done = subprocess.run([sys.executable, "-E", "-P", "-c", PROGRAM], cwd="/", capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        edge_cases, readings, fields = map(int, done.stdout.split())
        self.assertGreater(edge_cases, 0)
        self.assertEqual(readings, 23)
        self.assertGreater(fields, 0)


if __name__ == "__main__":
    unittest.main()
