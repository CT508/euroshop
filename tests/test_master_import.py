import os
import unittest

from euroshop import db
from euroshop.master_import import import_master_csv

HERE = os.path.dirname(__file__)
SAMPLE = os.path.join(HERE, "..", "sample_data")
HEADER = "brand;mpns;eans;title;category;unit_type;unit_quantity;description;image_urls\n"


def csv_bytes(*rows: str, header: str = HEADER) -> bytes:
    return (header + "\n".join(rows) + "\n").encode("utf-8")


class MasterImportTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")

    def count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_sample_catalog_imports_cleanly(self):
        with open(os.path.join(SAMPLE, "master_catalog.csv"), "rb") as f:
            r = import_master_csv(self.conn, f.read())
        self.assertIsNone(r.fatal)
        self.assertEqual(r.errors, [])
        self.assertEqual(r.created, 7)
        self.assertEqual(self.count("products"), 7)

    def test_error_file_reports_each_problem(self):
        with open(os.path.join(SAMPLE, "master_catalog_with_errors.csv"), "rb") as f:
            r = import_master_csv(self.conn, f.read())
        self.assertEqual(r.created, 1)
        self.assertEqual(r.failed, 5)
        bad_lines = sorted({e.row for e in r.errors})
        self.assertEqual(bad_lines, [3, 4, 5, 6, 7])
        joined = " ".join(e.message for e in r.errors)
        self.assertIn("kontrolciffer", joined)
        self.assertIn("brand mangler", joined)
        self.assertIn("maks 3", joined)
        self.assertIn("unit_type", joined)
        self.assertIn("linje 2", joined)

    def test_dry_run_saves_nothing(self):
        r = import_master_csv(self.conn, csv_bytes(
            "Epson;C13T44J340|C13T44J34N;8715946727745;Magenta;Blæk;ml;700;;"), dry_run=True)
        self.assertEqual(r.created, 1)
        self.assertEqual(self.count("products"), 0)
        self.assertEqual(self.count("product_mpns"), 0)

    def test_reimport_updates_instead_of_duplicating(self):
        import_master_csv(self.conn, csv_bytes("Epson;C13T44J340;8715946727745;Gammel titel;Blæk;ml;700;;"))
        r = import_master_csv(self.conn, csv_bytes(
            "Epson;C13T44J340|C13T44J34N;8715946727745;Ny titel;Blæk;ml;700;;"))
        self.assertEqual((r.created, r.updated), (0, 1))
        self.assertEqual(self.count("products"), 1)
        self.assertEqual(self.count("product_mpns"), 2)
        title = self.conn.execute("SELECT title FROM products").fetchone()[0]
        self.assertEqual(title, "Ny titel")

    def test_identifiers_on_two_products_is_rejected(self):
        import_master_csv(self.conn, csv_bytes(
            "Epson;C13T44J340;2000000000039;A;Blæk;ml;700;;",
            "Epson;C13T44Q340;2000000000046;B;Blæk;ml;350;;"))
        r = import_master_csv(self.conn, csv_bytes(
            "Epson;C13T44J340;2000000000046;Blandet;Blæk;ml;700;;"))
        self.assertEqual(r.failed, 1)
        self.assertIn("flere forskellige masterprodukter", r.errors[0].message)

    def test_mpn_is_unique_across_brands(self):
        # Brand indgår ikke i match, så et producentnummer må kun findes på ét produkt
        r = import_master_csv(self.conn, csv_bytes(
            "Epson;A1234;;Epson-vare;Blæk;none;;;",
            "Canon;A-1234;;Canon-vare;Blæk;none;;;"))
        self.assertEqual(r.created, 1)
        self.assertIn("står også på linje 2", r.errors[0].message)

    def test_comma_separator_danish_headers_and_cp1252(self):
        data = ("Mærke,Varenummer,EAN,Titel,Enhed,Mængde\n"
                "Epson,C13T44J340,8715946727745,Blæk magenta,ml,\"700,0\"\n").encode("cp1252")
        r = import_master_csv(self.conn, data)
        self.assertEqual((r.created, r.errors), (1, []))
        qty = self.conn.execute("SELECT unit_quantity FROM products").fetchone()[0]
        self.assertEqual(qty, 700.0)

    def test_missing_columns_is_fatal(self):
        r = import_master_csv(self.conn, b"brand;title\nEpson;X\n")
        self.assertIn("mpns", r.fatal)
        self.assertEqual(self.count("products"), 0)

    def test_unit_quantity_required_for_unit(self):
        r = import_master_csv(self.conn, csv_bytes("Epson;X1;;Papir;Papir;m2;;;"))
        self.assertIn("unit_quantity mangler", r.errors[0].message)

    def test_bad_image_url(self):
        r = import_master_csv(self.conn, csv_bytes("Epson;X1;;P;;none;;;javascript:alert(1)"))
        self.assertIn("billed-URL", r.errors[0].message)


if __name__ == "__main__":
    unittest.main()
