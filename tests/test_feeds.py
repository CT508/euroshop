import os
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from euroshop.feeds import (FeedError, iter_feed_items, normalize_availability, parse_price,
                            sale_is_active)

HERE = os.path.dirname(__file__)
FEEDS = os.path.join(HERE, "..", "sample_data", "feeds")


def tmpfile(content: str | bytes, suffix=".xml") -> str:
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        f.write(content.encode("utf-8") if isinstance(content, str) else content)
    return path


class PriceTests(unittest.TestCase):
    def check(self, raw, amount, cur):
        m = parse_price(raw)
        self.assertIsNotNone(m, raw)
        self.assertEqual((m.amount, m.currency), (Decimal(amount), cur), raw)

    def test_formats(self):
        self.check("11951.83 DKK", "11951.83", "DKK")
        self.check("2.099,00 DKK", "2099.00", "DKK")
        self.check("1,299.50 EUR", "1299.50", "EUR")
        self.check("264,50 EUR", "264.50", "EUR")
        self.check("EUR 12.5", "12.50", "EUR")
        self.check("€12,50", "12.50", "EUR")
        self.check("1.149,00 PLN", "1149.00", "PLN")
        self.check("899", "899.00", None)

    def test_invalid(self):
        for raw in (None, "", "DKK", "0.00 DKK", "-5 DKK", "gratis"):
            self.assertIsNone(parse_price(raw), raw)

    def test_sale_window(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.assertTrue(sale_is_active(None, now))
        self.assertTrue(sale_is_active("2026-12-01T00:00+0100/2026-12-24T23:59+0100", now))
        self.assertFalse(sale_is_active("2026-11-01T00:00+0100/2026-11-30T23:59+0100", now))
        self.assertFalse(sale_is_active("2027-01-01T00:00+0100/2027-01-31T23:59+0100", now))

    def test_availability(self):
        self.assertEqual(normalize_availability("in stock"), "in_stock")
        self.assertEqual(normalize_availability("out_of_stock"), "out_of_stock")
        self.assertEqual(normalize_availability(""), "unknown")


class ParserTests(unittest.TestCase):
    def test_rss_google_feed(self):
        items = list(iter_feed_items(os.path.join(FEEDS, "shop_dk.xml")))
        self.assertEqual(len(items), 7)
        first = items[0]
        self.assertEqual(first["gtin"], "8715946727745")
        self.assertEqual(first["brand"], "EpsonPrinter")
        self.assertEqual(first["price"], "2039.68 DKK")
        self.assertEqual(first["product_detail"][0]["attribute_value"], "0,20 kg")
        self.assertEqual(items[4]["id"], "100705-Black")

    def test_tsv_feed(self):
        items = list(iter_feed_items(os.path.join(FEEDS, "shop_pl.tsv")))
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["price"], "1.149,00 PLN")

    def test_g_title_wins_over_plain_title(self):
        p = tmpfile('<rss xmlns:g="http://base.google.com/ns/1.0"><channel><item>'
                    '<title>Almindelig</title><g:title>Google</g:title><g:id>1</g:id></item></channel></rss>')
        self.assertEqual(next(iter_feed_items(p))["title"], "Google")
        os.remove(p)

    def test_atom_feed(self):
        p = tmpfile('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:g="http://base.google.com/ns/1.0">'
                    '<entry><g:id>A1</g:id><g:price>10 EUR</g:price></entry></feed>')
        self.assertEqual(next(iter_feed_items(p))["id"], "A1")
        os.remove(p)

    def test_entity_attack_rejected(self):
        p = tmpfile('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                    '<rss><channel><item><title>&x;</title></item></channel></rss>')
        with self.assertRaises(FeedError):
            list(iter_feed_items(p))
        os.remove(p)

    def test_broken_xml_raises(self):
        p = tmpfile('<rss><channel><item><g:id>1</g:id></item><item><title>uafsluttet')
        with self.assertRaises(FeedError):
            list(iter_feed_items(p))
        os.remove(p)

    def test_empty_file(self):
        p = tmpfile("")
        with self.assertRaises(FeedError):
            list(iter_feed_items(p))
        os.remove(p)


if __name__ == "__main__":
    unittest.main()
