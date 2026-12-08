import unittest

from euroshop.normalize import (
    InvalidGTIN, display_gtin, normalize_brand, normalize_gtin, normalize_mpn, split_multi,
)


class GTINTests(unittest.TestCase):
    def test_ean13_padded_to_14(self):
        self.assertEqual(normalize_gtin("8715946727745"), "08715946727745")

    def test_formats_are_equal(self):
        self.assertEqual(normalize_gtin("08715946727745"), normalize_gtin("8715946727745"))
        self.assertEqual(normalize_gtin(" 8715946 727745 "), "08715946727745")
        self.assertEqual(normalize_gtin("8715946727745.0"), "08715946727745")

    def test_upc12_and_ean8(self):
        self.assertEqual(normalize_gtin("036000291452"), "00036000291452")  # UPC-A
        self.assertEqual(normalize_gtin("96385074"), "00000096385074")      # EAN-8

    def test_rejects_bad_check_digit(self):
        with self.assertRaises(InvalidGTIN):
            normalize_gtin("8715946727746")

    def test_rejects_garbage(self):
        for bad in ("", "abc", "12345", "0000000000000", "5.70123E+12"):
            with self.assertRaises(InvalidGTIN):
                normalize_gtin(bad)

    def test_display(self):
        self.assertEqual(display_gtin("08715946727745"), "8715946727745")


class MPNTests(unittest.TestCase):
    def test_format_only(self):
        self.assertEqual(normalize_mpn("c13t44j340"), "C13T44J340")
        self.assertEqual(normalize_mpn("C13T-44J3 40"), "C13T44J340")

    def test_suffix_variants_stay_different(self):
        # 100 % match: 40 og 4N er forskellige numre – begge skal stå i masteren
        self.assertNotEqual(normalize_mpn("C13T44J340"), normalize_mpn("C13T44J34N"))

    def test_brand(self):
        self.assertEqual(normalize_brand("  EPSON  "), normalize_brand("Epson"))

    def test_split(self):
        self.assertEqual(split_multi("a| b ||c"), ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
