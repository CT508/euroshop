"""Import af leverandørfeeds: 100 % match mod masterkataloget og opdatering af tilbud.

Regler:
  1. EAN (gyldigt kontrolciffer) findes i masteren  -> match
  2. ellers: brand (evt. via fast alias) + fuldt producentnummer findes i masteren -> match
  3. peger EAN og producentnummer på to forskellige masterprodukter -> afvises (konflikt)
  Alt andet ignoreres og tælles kun i rapporten.

Kun nye varer (condition = new eller tom) medtages.

Sikring: falder antallet af match med mere end 30 % i forhold til sidste gode kørsel,
gemmes intet, og de gamle tilbud bevares (typisk et halvt hentet eller ødelagt feed).
"""

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from .countries import currency_for, normalize_country, parse_country_list
from .feeds import FeedError, iter_feed_items, normalize_availability, parse_price, sale_is_active
from .normalize import InvalidGTIN, normalize_brand, normalize_gtin, normalize_mpn

DROP_THRESHOLD = Decimal("0.70")    # mindst 70 % af sidste kørsels match
MIN_BASELINE = 20                  # sikringen gælder først, når et feed har haft 20+ match
MAX_UNMATCHED_SAMPLES = 200
CENT = Decimal("0.01")


# --------------------------------------------------------------------------- shops

def create_shop(conn, name: str, home_country: str, delivery: str | list[str],
                oss: bool = True, b2b: bool = False, website: str | None = None) -> int:
    hc = normalize_country(home_country)
    if not hc:
        raise ValueError(f"Ukendt land: {home_country}")
    countries = parse_country_list(delivery) if isinstance(delivery, str) else delivery
    if hc not in countries:
        countries = [hc] + countries
    cur = conn.execute(
        "INSERT INTO shops (name, website, home_country, oss, b2b) VALUES (?,?,?,?,?)",
        (name.strip(), website, hc, int(oss), int(b2b)))
    sid = cur.lastrowid
    conn.executemany("INSERT INTO shop_delivery_countries (shop_id, country) VALUES (?,?)",
                     [(sid, c) for c in countries])
    return sid


def set_delivery_countries(conn, shop_id: int, countries: list[str]) -> None:
    conn.execute("DELETE FROM shop_delivery_countries WHERE shop_id=?", (shop_id,))
    conn.executemany("INSERT INTO shop_delivery_countries (shop_id, country) VALUES (?,?)",
                     [(shop_id, c) for c in countries])


def add_feed(conn, shop_id: int, country: str, url: str | None = None) -> int:
    c = normalize_country(country)
    if not c:
        raise ValueError(f"Ukendt land: {country}")
    return conn.execute("INSERT INTO shop_feeds (shop_id, url, country) VALUES (?,?,?)",
                        (shop_id, url, c)).lastrowid


def set_brand_aliases(conn, text: str) -> list[str]:
    """Linjer på formen 'EpsonPrinter = Epson'. Returnerer fejlbeskeder."""
    errors, pairs = [], []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            errors.append(f"Linje {i}: mangler '='")
            continue
        alias, _, brand = line.partition("=")
        a, b = normalize_brand(alias), normalize_brand(brand)
        if not a or not b:
            errors.append(f"Linje {i}: tomt alias eller brand")
            continue
        pairs.append((a, b))
    if not errors:
        conn.execute("DELETE FROM brand_aliases")
        conn.executemany("INSERT OR REPLACE INTO brand_aliases (alias_norm, brand_norm) VALUES (?,?)",
                         pairs)
    return errors


# --------------------------------------------------------------------------- import

@dataclass
class FeedReport:
    feed_id: int
    status: str = "running"
    message: str = ""
    rows_total: int = 0
    matched: int = 0
    offers_saved: int = 0
    offers_removed: int = 0
    reasons: Counter = field(default_factory=Counter)
    unmatched: list = field(default_factory=list)


def _load_lookup(conn):
    gtins = dict(conn.execute("SELECT gtin, product_id FROM product_gtins").fetchall())
    mpns = {(b, m): pid for b, m, pid in
            conn.execute("SELECT brand_norm, mpn_norm, product_id FROM product_mpns")}
    aliases = dict(conn.execute("SELECT alias_norm, brand_norm FROM brand_aliases").fetchall())
    return gtins, mpns, aliases


def _match(item, gtins, mpns, aliases, report):
    """Returnerer (product_id, matched_by) eller (None, årsag)."""
    pid_ean = None
    raw_gtin = item.get("gtin") or item.get("ean")
    gtin_valid = False
    if raw_gtin:
        try:
            g = normalize_gtin(raw_gtin)
            gtin_valid = True
            pid_ean = gtins.get(g)
        except InvalidGTIN:
            report.reasons["ugyldig EAN (forsøger producentnummer)"] += 1

    pid_mpn = None
    mpn = normalize_mpn(item.get("mpn"))
    if mpn:
        b = normalize_brand(item.get("brand"))
        b = aliases.get(b, b)
        pid_mpn = mpns.get((b, mpn))

    if pid_ean and pid_mpn and pid_ean != pid_mpn:
        return None, "konflikt: EAN og producentnummer peger på forskellige produkter"
    if pid_ean:
        return pid_ean, "ean"
    if pid_mpn:
        return pid_mpn, "mpn"
    if not raw_gtin and not mpn:
        return None, "mangler både EAN og producentnummer"
    return None, "ingen match i masterkataloget" if gtin_valid or mpn else "ingen gyldig identifikator"


def import_feed(conn: sqlite3.Connection, feed_id: int, path: str) -> FeedReport:
    feed = conn.execute(
        """SELECT f.*, s.name AS shop_name FROM shop_feeds f JOIN shops s ON s.id = f.shop_id
           WHERE f.id = ?""", (feed_id,)).fetchone()
    if not feed:
        raise ValueError(f"Feed {feed_id} findes ikke")
    report = FeedReport(feed_id=feed_id)
    run_id = conn.execute("INSERT INTO feed_runs (feed_id) VALUES (?)", (feed_id,)).lastrowid

    country = feed["country"]
    expected_currency = currency_for(country)
    vat_pct = Decimal(conn.execute("SELECT standard_rate FROM vat_rates WHERE country=?",
                                   (country,)).fetchone()[0])
    vat_factor = 1 + vat_pct / 100
    gtins, mpns, aliases = _load_lookup(conn)

    offers: dict[int, dict] = {}
    try:
        for item in iter_feed_items(path):
            report.rows_total += 1
            cond = (item.get("condition") or "new").strip().lower()
            if cond not in ("new", "ny", "neu"):
                report.reasons["ikke ny vare (condition)"] += 1
                continue

            pid, how = _match(item, gtins, mpns, aliases, report)
            if pid is None:
                report.reasons[how] += 1
                if len(report.unmatched) < MAX_UNMATCHED_SAMPLES and how.startswith("ingen match"):
                    report.unmatched.append({
                        "id": item.get("id", ""), "title": (item.get("title") or "")[:120],
                        "brand": item.get("brand", ""), "gtin": item.get("gtin", ""),
                        "mpn": item.get("mpn", "")})
                continue

            price = parse_price(item.get("price"))
            sale = parse_price(item.get("sale_price"))
            if sale and sale_is_active(item.get("sale_price_effective_date")) and \
                    (price is None or sale.amount < price.amount):
                price = sale
            if price is None:
                report.reasons["ugyldig eller manglende pris"] += 1
                continue
            currency = price.currency or expected_currency
            if currency != expected_currency:
                report.reasons[f"forkert valuta ({currency}, forventet {expected_currency})"] += 1
                continue

            report.matched += 1
            avail = normalize_availability(item.get("availability"))
            prev = offers.get(pid)
            # Flere rækker for samme produkt: behold den billigste (på lager foretrækkes)
            if prev is not None:
                report.reasons["dublet i feedet (billigste beholdt)"] += 1
                better = (avail == "in_stock", -price.amount) > \
                         (prev["availability"] == "in_stock", -Decimal(prev["price_gross"]))
                if not better:
                    continue
            net = (price.amount / vat_factor).quantize(CENT, ROUND_HALF_UP)
            offers[pid] = {
                "price_gross": str(price.amount), "currency": currency,
                "vat_rate": str(vat_pct), "price_net": str(net), "availability": avail,
                "url": item.get("link") or None, "feed_item_id": item.get("id") or None,
                "matched_by": how,
            }
    except FeedError as exc:
        return _finish(conn, run_id, report, "failed", f"Feedet kunne ikke læses: {exc}")

    baseline = feed["last_matched"] or 0
    if baseline >= MIN_BASELINE and Decimal(len(offers)) < Decimal(baseline) * DROP_THRESHOLD:
        return _finish(conn, run_id, report, "blocked",
                       f"Kun {len(offers)} match mod {baseline} sidst – over 30 % fald. "
                       "Intet er ændret; de gamle priser bevares. Tjek feedet.")

    conn.execute("BEGIN")
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT product_id FROM offers WHERE feed_id=?", (feed_id,))}
        for pid, o in offers.items():
            conn.execute(
                """INSERT INTO offers (shop_id, feed_id, product_id, country, price_gross, currency,
                       vat_rate, price_net, availability, url, feed_item_id, matched_by, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
                   ON CONFLICT (shop_id, product_id, country) DO UPDATE SET
                       feed_id=excluded.feed_id, price_gross=excluded.price_gross,
                       currency=excluded.currency, vat_rate=excluded.vat_rate,
                       price_net=excluded.price_net, availability=excluded.availability,
                       url=excluded.url, feed_item_id=excluded.feed_item_id,
                       matched_by=excluded.matched_by, updated_at=datetime('now')""",
                (feed["shop_id"], feed_id, pid, country, o["price_gross"], o["currency"],
                 o["vat_rate"], o["price_net"], o["availability"], o["url"],
                 o["feed_item_id"], o["matched_by"]))
        gone = existing - offers.keys()
        for pid in gone:
            conn.execute("DELETE FROM offers WHERE feed_id=? AND product_id=?", (feed_id, pid))
        conn.execute(
            "UPDATE shop_feeds SET last_matched=?, last_success_at=datetime('now') WHERE id=?",
            (len(offers), feed_id))
        report.offers_saved = len(offers)
        report.offers_removed = len(gone)
        _finish(conn, run_id, report, "ok", "", commit=True)
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return report


def _finish(conn, run_id, report, status, message, commit=False):
    report.status, report.message = status, message
    conn.execute(
        """UPDATE feed_runs SET finished_at=datetime('now'), status=?, message=?, rows_total=?,
               matched=?, offers_saved=?, offers_removed=?, reasons_json=?, unmatched_json=?
           WHERE id=?""",
        (status, message, report.rows_total, report.matched, report.offers_saved,
         report.offers_removed, json.dumps(dict(report.reasons.most_common()), ensure_ascii=False),
         json.dumps(report.unmatched, ensure_ascii=False), run_id))
    if commit:
        conn.execute("COMMIT")
    return report
