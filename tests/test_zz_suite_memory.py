"""The suite process's own peak footprint stays inside the suite target.

The file name sorts last, so under `python3 -m unittest discover -s tests` this runs after every other
module and sees the whole suite's peak so far. Phase 2 updates `suite_peak_bytes` on purpose.
"""
import json
import os
import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class SuiteMemoryTests(unittest.TestCase):
    def test_suite_process_peak_footprint_within_target(self):
        """§10.1 failure caught: the asserted behavior “suite process peak footprint within target” regresses; Diego, who runs the full validation suite on a bounded machine, could receive an incorrect result for that case."""
        target = json.loads((REPO / "tests/fixtures/memory_targets.json").read_text())["suite_peak_bytes"]
        report = subprocess.run(["footprint", "-f", "bytes", "-p", str(os.getpid())],
                                capture_output=True, text=True, check=True).stdout
        peak = int(re.search(r"phys_footprint_peak:\s*(\d+)", report).group(1))
        self.assertLessEqual(peak, target)


if __name__ == "__main__":
    unittest.main()
