"""The pyarrow text reader returns the same frame as the pandas reader it replaced."""
import importlib.util
import tempfile
import unittest
import warnings
from pathlib import Path

import pandas as pd

_SOURCE = Path(__file__).resolve().parents[1] / "data-cleanup/tablea2_parsefilter_repair.py"
_spec = importlib.util.spec_from_file_location("repair_for_text_reader", _SOURCE)
repair = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repair)

CASES = {
    "bom_numeric_first_column": b"\xef\xbb\xbfA,B\n007,1\n2,3\n",
    "quoted_newline_in_header": b'A,"B\nX",C\n1,2,3\n',
    "quoted_newline_null_blank": b'A,B,C\n1,NULL,\n"x\ny",2,3\n',
    "short_row": b"A,B,C\n1,2\n4,5,6\n",
    "blank_line": b"A,B,C\n1,2,3\n\n4,5,6\n",
    "invalid_utf8": b"A,B,C\n1,\xff,3\n",
    "numeric_text": b"A,B,C\n01,2.5,3\n",
}


class TextReaderTests(unittest.TestCase):
    def test_matches_pandas_reader(self):
        with tempfile.TemporaryDirectory() as scratch:
            for name, data in CASES.items():
                with self.subTest(name):
                    path = Path(scratch) / f"{name}.csv"
                    path.write_bytes(data)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        expected = repair._read_text_frame_pandas(path)
                    pd.testing.assert_frame_equal(repair._read_text_frame(path), expected, check_exact=True)


if __name__ == "__main__":
    unittest.main()
