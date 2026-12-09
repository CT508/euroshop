import os
import shutil
import tempfile
import unittest
from unittest import mock

from euroshop import db, nightly
from euroshop.feed_import import add_feed, create_shop
from euroshop.feeds import FeedError, FetchResult, parse_ecb_rates
from euroshop.master_import import import_master_csv
from euroshop.pricing import offers_for_product

HERE = os.path.dirname(__file__)
SAMPLE = os.path.join(HERE, "..", "sample_data")
FEED = os.path.join(SAMPLE, "feeds", "shop_dk.xml")
MAGENTA = 3

ECB_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
 <Cube><Cube time="2026-12-08"><Cube currency="USD" rate="1.1650"/>
 <Cube currency="DKK" rate="7.4720"/><Cube currency="SEK" rate="11.2000"/></Cube></Cube>
</gesmes:Envelope>"""


def copy_feed() -> str:
    fd, p = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    shutil.copy(FEED, p)
    return p


class NightlyTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        with open(os.path.join(SAMPLE, "master_catalog.csv"), "rb") as f:
            import_master_csv(self.conn, f.read())
        self.shop = create_shop(self.conn, "DK-shop", "DK", "DK")
        self.feed = add_feed(self.conn, self.shop, "DK", "https://shop.example/feed.xml")

    def status(self):
        return self.conn.execute("SELECT status FROM feed_runs ORDER BY id DESC").fetchone()[0]

    def test_identical_file_is_skipped_but_confirmed(self):
        self.assertEqual(nightly.run_feed(self.conn, self.feed, FEED).status, "ok")
        self.conn.execute("UPDATE offers SET updated_at = datetime('now', '-30 hours')")
        o = nightly.run_feed(self.conn, self.feed, FEED)
        self.assertEqual(o.status, "unchanged")
        fresh = self.conn.execute(
            "SELECT COUNT(*) FROM offers WHERE updated_at >= datetime('now','-1 minutes')").fetchone()[0]
        self.assertEqual(fresh, 4)

    def test_304_not_modified(self):
        nightly.run_feed(self.conn, self.feed, FEED)
        with mock.patch.object(nightly, "fetch_feed", return_value=FetchResult(None)):
            o = nightly.run_feed(self.conn, self.feed)
        self.assertEqual(o.status, "unchanged")
        self.assertEqual(self.status(), "unchanged")

    def test_etag_is_stored_after_download(self):
        with mock.patch.object(nightly, "fetch_feed",
                               return_value=FetchResult(copy_feed(), '"abc"', "Tue, 08 Dec 2026 01:00:00 GMT")):
            nightly.run_feed(self.conn, self.feed)
        row = self.conn.execute("SELECT etag, last_modified FROM shop_feeds WHERE id=?", (self.feed,)).fetchone()
        self.assertEqual(row[0], '"abc"')

    def test_failed_download_keeps_offers(self):
        nightly.run_feed(self.conn, self.feed, FEED)
        with mock.patch.object(nightly, "fetch_feed", side_effect=FeedError("timeout")):
            o = nightly.run_feed(self.conn, self.feed)
        self.assertEqual(o.status, "failed")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0], 4)

    def test_run_all(self):
        with mock.patch.object(nightly, "fetch_feed", side_effect=lambda *a, **k: FetchResult(copy_feed())):
            outcomes = nightly.run_all(self.conn, progress=lambda m: None)
        self.assertEqual([o.status for o in outcomes], ["ok"])

    def test_stale_offers_hidden(self):
        nightly.run_feed(self.conn, self.feed, FEED)
        self.assertEqual(len(offers_for_product(self.conn, MAGENTA, "DK")), 1)
        self.conn.execute("UPDATE offers SET updated_at = datetime('now', '-49 hours')")
        self.assertEqual(offers_for_product(self.conn, MAGENTA, "DK"), [])

    def test_ecb_rates(self):
        date, rates = parse_ecb_rates(ECB_XML)
        self.assertEqual(date, "2026-12-08")
        self.assertEqual(rates["DKK"], "7.4720")
        with mock.patch.object(nightly, "fetch_ecb_rates", return_value=(date, rates)):
            msg = nightly.update_fx_rates(self.conn)
        self.assertIn("2026-12-08", msg)
        dkk = self.conn.execute("SELECT per_eur FROM fx_rates WHERE currency='DKK'").fetchone()[0]
        self.assertEqual(dkk, "7.4720")

    def test_ecb_failure_keeps_old_rates(self):
        with mock.patch.object(nightly, "fetch_ecb_rates", side_effect=FeedError("nede")):
            msg = nightly.update_fx_rates(self.conn)
        self.assertIn("ADVARSEL", msg)


if __name__ == "__main__":
    unittest.main()
