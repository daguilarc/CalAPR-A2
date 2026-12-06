"""T7 filing eligibility and optional CSV diagnostics through the engine entry point."""
import unittest
from pathlib import Path
from runpy import run_path

import pandas as pd


helpers = run_path(str(Path(__file__).with_name("test_materialize.py")))
engine, source, SOURCE_COLUMNS = (helpers[name] for name in ("engine", "source", "SOURCE_COLUMNS"))
NO_EDGE_CASES = Path(__file__).with_name("fixtures") / "no_edge_cases.json"


class StageEntrypointTests(unittest.TestCase):
    def test_invalid_filing_cannot_relocate_a_valid_stage(self):
        rows = [
            source(2017, "10 Pine St", permit="2019-03-15"),
            source(2019, "12 Oak St", permit="2019-06-11"),
            source(2020, "14 Elm St", permit="2019-01-28"),
        ]
        frame = pd.DataFrame(rows, columns=SOURCE_COLUMNS, dtype="string[pyarrow]")
        # synthetic records: none is an edge-case record, so the run reads an empty edge-case file
        cleaned, (changes, _) = engine.apply_stage_rules(frame.copy(), edge_cases=NO_EDGE_CASES)
        self.assertEqual(list(cleaned["STREET_ADDRESS"]), ["12 Oak St", "14 Elm St"])
        self.assertIn((1, "permit", "invalid_filing_year"),
                      [(r["src"], r["stage"], r["rule"]) for r in changes])
        self.assertIn((3, "2019"),
                      [(r["src"], str(r["destination_year"])) for r in changes
                       if r["action"] == "stage_relocated"])
        control, _ = engine.apply_stage_rules(frame.copy(), valid_years=range(2017, 2026), edge_cases=NO_EDGE_CASES)
        self.assertEqual(int(pd.to_numeric(control["NO_BUILDING_PERMITS"]).sum()), 3)


if __name__ == "__main__":
    unittest.main()
