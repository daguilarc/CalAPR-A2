"""The loader rejects an export it cannot read as written (S). Failure caught: a malformed export is cleaned as if
whole and Diego publishes counts with rows silently dropped, padded or shifted; the error must name the line."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("load_structure_cleaner", REPO / "data-cleanup/tablea2_parsefilter_repair.py")
cleaner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleaner)

HEADER = "JURIS_NAME,CNTY_NAME,YEAR,NOTES\n"


def load_bytes(data):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "export.csv"
        path.write_bytes(data)
        return cleaner.load_records(path)


class LoadStructureTests(unittest.TestCase):
    def test_a_well_formed_file_loads(self):
        df = load_bytes((HEADER + 'TOWN,Alameda,2023,"two\nlines"\n\nCITY,Kern,2024,NULL\n').encode())
        self.assertEqual(len(df), 2)
        self.assertEqual(df["NOTES"].iloc[0], "two\nlines")
        self.assertEqual(str(df["YEAR"].dtype), "Int64")

    def test_each_malformed_record_is_rejected_naming_its_line(self):
        cases = {
            "short record": (HEADER + "TOWN,Alameda,2023,a\nCITY,Kern,2024\n", "line 3"),
            "wide record": (HEADER + "TOWN,Alameda,2023,a,extra\n", "line 2"),
            "NUL byte": (HEADER + "TOWN,Alameda,2023,a\x00b\n", "line 2"),
            "carriage return in a field": (HEADER + 'TOWN,Alameda,2023,"a\rb"\n', "line 2"),
        }
        for label, (text, where) in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(cleaner.InputStructureError) as raised:
                    load_bytes(text.encode())
                self.assertIn(where, str(raised.exception))

    def test_a_byte_order_mark_loads_with_the_same_columns_and_types(self):
        df = load_bytes("\ufeffYEAR,JURIS_NAME,ACUTELY_LOW_INCOME_DR\n2023,TOWN,5\n".encode())
        self.assertEqual(list(df.columns), ["YEAR", "JURIS_NAME", "ACUTELY_LOW_INCOME_DR"])
        self.assertEqual(str(df["YEAR"].dtype), "Int64")

    def test_each_malformed_header_is_rejected(self):
        cases = {
            "duplicate name": "JURIS_NAME,YEAR,YEAR\nTOWN,2023,2023\n",
            "blank name": "JURIS_NAME,,YEAR\nTOWN,a,2023\n",
            "space around a name": "JURIS_NAME,YEAR ,NOTES\nTOWN,2023,a\n",
            "carriage return in a name": 'JURIS_NAME,"YE\rAR",NOTES\nTOWN,2023,a\n',
            "line break in a name": 'JURIS_NAME,"YE\nAR",NOTES\nTOWN,2023,a\n',
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(cleaner.InputStructureError) as raised:
                    load_bytes(text.encode())
                self.assertIn("header", str(raised.exception))

    def test_invalid_utf8_is_rejected(self):
        with self.assertRaises(cleaner.InputStructureError):
            load_bytes(HEADER.encode() + b"TOWN,Alameda,2023,caf\xe9\n")


if __name__ == "__main__":
    unittest.main()
