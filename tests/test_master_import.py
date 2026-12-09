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
        self.assertEqual(r.created, 1)                 # kun linje 4 (brand tages fra titlen)
        self.assertEqual(r.failed, 5)
        bad_lines = sorted({e.row for e in r.errors})
        self.assertEqual(bad_lines, [2, 3, 5, 6, 7])   # 2 og 7 deler producentnummer -> begge afvist
        joined = " ".join(e.message for e in r.errors)
        self.assertIn("kontrolciffer", joined)
        self.assertIn("maks 3", joined)
        self.assertIn("unit_type", joined)
        self.assertIn("også på linje 2", joined)
        brand = self.conn.execute("SELECT brand FROM products").fetchone()[0]
        self.assertEqual(brand, "Epson")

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
        self.assertEqual(r.created, 0)                 # tvetydigt nummer -> begge rækker afvist
        self.assertEqual(r.failed, 2)

    def test_mpn_only_and_ean_only_rows(self):
        r = import_master_csv(self.conn, b"title;mpns;eans\nKun nummer;C13T44J340;\nKun EAN;;8715946727745\n")
        self.assertEqual((r.created, r.errors), (2, []))

    def test_comma_separator_danish_headers_and_cp1252(self):
        data = ("Mærke,Varenummer,EAN,Titel,Enhed,Mængde\n"
                "Epson,C13T44J340,8715946727745,Blæk magenta,ml,\"700,0\"\n").encode("cp1252")
        r = import_master_csv(self.conn, data)
        self.assertEqual((r.created, r.errors), (1, []))
        qty = self.conn.execute("SELECT unit_quantity FROM products").fetchone()[0]
        self.assertEqual(qty, 700.0)

    def test_missing_columns_is_fatal(self):
        r = import_master_csv(self.conn, b"brand;title\nEpson;X\n")
        self.assertIn("mpns eller eans", r.fatal)
        self.assertEqual(self.count("products"), 0)

    def test_erp_export_format(self):
        data = ('\ufeffPRODUCTS\r\nPROD_NUM;LANGUAGE_ID;PROD_NAME;VENDOR_NUM;PROD_BARCODE_NUMBER\r\n'
                '"92417";"26";"Epson Vivid Magenta T44J3 - 700 ml blækpatron";"C13T44J34N";"8715946727745"\r\n'
                '"101742";"26";"Epson Photo Black T6031";"C13T603100";"010343864443"\r\n'
                '"11642";"26";"Canon PFI-107MBK - Ugået";"";"4960999910932"\r\n'
                '"101206";"26";"Fuldt sæt uden numre";"";""\r\n'
                '"8841";"26";"Fuldt sæt A";"";"6953400312027"\r\n'
                '"8842";"26";"Fuldt sæt B";"";"6953400312027"\r\n').encode("utf-8")
        r = import_master_csv(self.conn, data)
        self.assertIsNone(r.fatal)
        self.assertEqual(r.created, 3)                 # to med begge numre + én kun med EAN
        self.assertEqual(sorted({e.row for e in r.errors}), [6, 7, 8])   # linjenumre i filen
        self.assertIn("hverken EAN eller producentnummer", r.errors[0].message)
        self.assertIn("står på 2 rækker", r.errors[1].message)
        row = self.conn.execute("SELECT brand, source_ref FROM products WHERE title LIKE 'Canon%'").fetchone()
        self.assertEqual(tuple(row), ("Canon", "11642"))

    def test_unit_quantity_required_for_unit(self):
        r = import_master_csv(self.conn, csv_bytes("Epson;X1;;Papir;Papir;m2;;;"))
        self.assertIn("unit_quantity mangler", r.errors[0].message)

    def test_bad_image_url(self):
        r = import_master_csv(self.conn, csv_bytes("Epson;X1;;P;;none;;;javascript:alert(1)"))
        self.assertIn("billed-URL", r.errors[0].message)


if __name__ == "__main__":
    unittest.main()
