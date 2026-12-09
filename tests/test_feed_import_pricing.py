import os
import tempfile
import unittest
from decimal import Decimal

from euroshop import db
from euroshop.feed_import import add_feed, create_shop, import_feed
from euroshop.master_import import import_master_csv
from euroshop.pricing import convert, offers_for_product

HERE = os.path.dirname(__file__)
SAMPLE = os.path.join(HERE, "..", "sample_data")
FEEDS = os.path.join(SAMPLE, "feeds")
MAGENTA = 3   # produkt-id for Epson T44J3 i master_catalog.csv
CYAN = 2


def rss(*items: str) -> str:
    body = "".join(f"<item>{i}</item>" for i in items)
    fd, path = tempfile.mkstemp(suffix=".xml")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'<rss xmlns:g="http://base.google.com/ns/1.0"><channel>{body}</channel></rss>')
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        with open(os.path.join(SAMPLE, "master_catalog.csv"), "rb") as f:
            r = import_master_csv(self.conn, f.read())
        assert r.created == 7, r.errors
        self.dk = create_shop(self.conn, "DK-shop", "DK", "DK,SE,IT,DE")
        self.de = create_shop(self.conn, "DE-shop", "DE", "ALL")
        self.pl = create_shop(self.conn, "PL-shop", "PL", "PL,DE", oss=False)
        self.dk_feed = add_feed(self.conn, self.dk, "DK")
        self.de_feed = add_feed(self.conn, self.de, "DE")
        self.pl_feed = add_feed(self.conn, self.pl, "PL")


class MatchingTests(Base):
    def test_dk_feed(self):
        r = import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.rows_total, 7)
        self.assertEqual(r.matched, 4)
        self.assertEqual(r.reasons["ikke ny vare (condition)"], 1)
        self.assertEqual(r.reasons["ugyldig eller manglende pris"], 1)
        self.assertEqual(r.reasons["ingen match i masterkataloget"], 1)

    def test_mpn_match_ignores_brand(self):
        # Feedet skriver 'EpsonPrinter' – brand bruges aldrig, kun producentnummeret
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        row = self.conn.execute("SELECT matched_by FROM offers WHERE product_id=?", (CYAN,)).fetchone()
        self.assertEqual(row[0], "mpn")
        p = rss("<g:id>1</g:id><g:brand>Helt andet brand</g:brand><g:mpn>C13T44Q340</g:mpn><g:price>100 SEK</g:price>",
                "<g:id>2</g:id><g:mpn>C13T44J140</g:mpn><g:price>100 SEK</g:price>")
        r = import_feed(self.conn, add_feed(self.conn, self.dk, "SE"), p)
        self.assertEqual(r.matched, 2)
        os.remove(p)

    def test_sale_price_is_used(self):
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        row = self.conn.execute("SELECT price_gross, price_net FROM offers WHERE product_id=1").fetchone()
        self.assertEqual(row[0], "1999.00")
        self.assertEqual(row[1], "1599.20")   # 1999 / 1,25

    def test_exact_mpn_only(self):
        p = rss("<g:id>1</g:id><g:brand>Epson</g:brand><g:mpn>C13T44J3</g:mpn><g:price>100 DKK</g:price>",
                "<g:id>2</g:id><g:brand>Epson</g:brand><g:mpn>c13t44j3-4n</g:mpn><g:price>100 DKK</g:price>")
        r = import_feed(self.conn, self.dk_feed, p)
        # 'C13T44J3' (uden endelse) matcher ikke; 'c13t44j3-4n' ensrettes til C13T44J34N og matcher
        self.assertEqual(r.matched, 1)
        os.remove(p)

    def test_conflict_is_rejected(self):
        p = rss("<g:id>1</g:id><g:brand>Epson</g:brand><g:gtin>8715946727745</g:gtin>"
                "<g:mpn>C13T44Q340</g:mpn><g:price>100 DKK</g:price>")
        r = import_feed(self.conn, self.dk_feed, p)
        self.assertEqual(r.matched, 0)
        self.assertIn("konflikt", " ".join(r.reasons))
        os.remove(p)

    def test_wrong_currency_rejected(self):
        r = import_feed(self.conn, self.pl_feed, os.path.join(FEEDS, "shop_pl.tsv"))
        self.assertEqual(r.matched, 2)
        self.assertEqual(r.reasons["forkert valuta (EUR, forventet PLN)"], 1)

    def test_duplicate_keeps_cheapest_in_stock(self):
        p = rss("<g:id>a</g:id><g:gtin>8715946727745</g:gtin><g:price>300 DKK</g:price><g:availability>in_stock</g:availability>",
                "<g:id>b</g:id><g:gtin>8715946727745</g:gtin><g:price>200 DKK</g:price><g:availability>out_of_stock</g:availability>",
                "<g:id>c</g:id><g:gtin>8715946727745</g:gtin><g:price>250 DKK</g:price><g:availability>in_stock</g:availability>")
        import_feed(self.conn, self.dk_feed, p)
        row = self.conn.execute("SELECT feed_item_id FROM offers").fetchone()
        self.assertEqual(row[0], "c")
        os.remove(p)

    def test_removed_products_disappear(self):
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        p = rss("<g:id>x</g:id><g:gtin>8715946727745</g:gtin><g:price>100 DKK</g:price>")
        r = import_feed(self.conn, self.dk_feed, p)
        self.assertEqual(r.offers_removed, 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 1)
        os.remove(p)


class SafetyTests(Base):
    def _feed(self, n):
        items = [f"<g:id>{i}</g:id><g:gtin>8715946727745</g:gtin><g:price>{100+i} DKK</g:price>" for i in range(n)]
        return rss(*items)

    def test_big_drop_is_blocked_and_old_offers_kept(self):
        self.conn.execute("UPDATE shop_feeds SET last_matched=100 WHERE id=?", (self.dk_feed,))
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))   # 4 match < 70
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 0)
        status = self.conn.execute("SELECT status FROM feed_runs ORDER BY id DESC").fetchone()[0]
        self.assertEqual(status, "blocked")

    def test_broken_feed_keeps_old_offers(self):
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        fd, p = tempfile.mkstemp(suffix=".xml")
        with os.fdopen(fd, "w") as f:
            f.write('<rss xmlns:g="http://base.google.com/ns/1.0"><channel><item><g:id>1')
        r = import_feed(self.conn, self.dk_feed, p)
        self.assertEqual(r.status, "failed")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 4)
        os.remove(p)


class PricingTests(Base):
    def setUp(self):
        super().setUp()
        import_feed(self.conn, self.dk_feed, os.path.join(FEEDS, "shop_dk.xml"))
        import_feed(self.conn, self.de_feed, os.path.join(FEEDS, "shop_de.xml"))
        import_feed(self.conn, self.pl_feed, os.path.join(FEEDS, "shop_pl.tsv"))

    def prices(self, country):
        return {o.shop_name: o for o in offers_for_product(self.conn, MAGENTA, country)}

    def test_same_country_shows_original_price(self):
        p = self.prices("DK")["DK-shop"]
        self.assertEqual(p.price, Decimal("2039.68"))
        self.assertFalse(p.converted)

    def test_oss_shop_uses_destination_vat(self):
        # 2039,68 / 1,25 = 1631,74 netto -> × 1,22 = 1990,72 DKK -> / 7,4731 = 266,39 EUR
        p = self.prices("IT")["DK-shop"]
        self.assertEqual(p.price, Decimal("266.39"))
        self.assertEqual(p.currency, "EUR")
        self.assertTrue(p.converted)

    def test_non_oss_shop_keeps_own_vat(self):
        # 1149 PLN inkl. polsk moms, samme bruttopris i Tyskland: 1149 / 4,449 = 258,26 EUR
        self.assertEqual(self.prices("DE")["PL-shop"].price, Decimal("258.26"))

    def test_only_shops_delivering_are_shown(self):
        self.assertNotIn("PL-shop", self.prices("IT"))      # leverer kun PL, DE
        self.assertNotIn("DK-shop", self.prices("CZ"))      # leverer ikke til CZ
        self.assertIn("DE-shop", self.prices("CZ"))         # leverer til ALL

    def test_sorted_by_price(self):
        offers = offers_for_product(self.conn, MAGENTA, "DE")
        self.assertEqual([o.price for o in offers], sorted(o.price for o in offers))

    def test_country_feed_preferred_over_home_feed(self):
        de_feed2 = add_feed(self.conn, self.dk, "DE")
        p = rss("<g:id>1</g:id><g:gtin>8715946727745</g:gtin><g:price>199.00 EUR</g:price>")
        import_feed(self.conn, de_feed2, p)
        o = self.prices("DE")["DK-shop"]
        self.assertEqual(o.price, Decimal("199.00"))
        self.assertFalse(o.converted)
        os.remove(p)

    def test_unit_price(self):
        p = self.prices("DK")["DK-shop"]
        self.assertEqual(p.unit_price, Decimal("2.91"))     # 2039,68 / 700 ml

    def test_convert_roundtrip(self):
        fx = {"EUR": Decimal(1), "DKK": Decimal("7.4731")}
        self.assertAlmostEqual(float(convert(Decimal("74.731"), "DKK", "EUR", fx)), 10.0, places=6)


if __name__ == "__main__":
    unittest.main()
