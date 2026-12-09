"""Prismotor: hvad koster et tilbud for en kunde i et givent land?

For hver shop, der leverer til kundens land:
  * Har shoppen et feed for netop det land, vises den pris uændret (ingen afrunding).
  * Ellers bruges prisen fra shoppens hjemlandsfeed:
      - OSS-shop:      nettopris × (1 + kundelandets moms)
      - ikke-OSS-shop: prisen inkl. shoppens egen moms (samme pris i alle lande)
  * Til sidst omregnes til kundelandets valuta via EUR (ECB-kurser).
Alle priser er ekskl. fragt. Tilbud, der ikke er bekræftet inden for STALE_HOURS, vises ikke.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .countries import currency_for

CENT = Decimal("0.01")
STALE_HOURS = 48     # tilbud der ikke er bekræftet af et feed i 48 timer, vises ikke


@dataclass
class PricedOffer:
    shop_id: int
    shop_name: str
    price: Decimal            # i kundelandets valuta, inkl. kundelandets moms
    currency: str
    source_country: str       # hvilket lands feed prisen kommer fra
    converted: bool           # True hvis prisen er beregnet (moms og/eller valuta omregnet)
    availability: str
    url: str | None
    updated_at: str
    unit_price: Decimal | None = None


def _rates(conn):
    vat = {c: Decimal(r) for c, r in conn.execute("SELECT country, standard_rate FROM vat_rates")}
    fx = {c: Decimal(r) for c, r in conn.execute("SELECT currency, per_eur FROM fx_rates")}
    return vat, fx


def convert(amount: Decimal, from_cur: str, to_cur: str, fx: dict) -> Decimal:
    if from_cur == to_cur:
        return amount
    return amount / fx[from_cur] * fx[to_cur]


def price_for_country(offer, shop, dest: str, vat: dict, fx: dict) -> tuple[Decimal, bool]:
    """Returnerer (pris i dest-valuta inkl. dest-moms, beregnet?)."""
    dest_cur = currency_for(dest)
    gross = Decimal(offer["price_gross"])
    if offer["country"] == dest:
        if offer["currency"] == dest_cur:
            return gross, False
        return convert(gross, offer["currency"], dest_cur, fx).quantize(CENT, ROUND_HALF_UP), True
    if shop["oss"]:
        amount = Decimal(offer["price_net"]) * (1 + vat[dest] / 100)
    else:
        amount = gross
    return convert(amount, offer["currency"], dest_cur, fx).quantize(CENT, ROUND_HALF_UP), True


def offers_for_product(conn, product_id: int, dest: str) -> list[PricedOffer]:
    vat, fx = _rates(conn)
    product = conn.execute("SELECT unit_type, unit_quantity FROM products WHERE id=?",
                           (product_id,)).fetchone()
    rows = conn.execute(
        """SELECT o.*, s.name AS shop_name, s.home_country, s.oss
           FROM offers o JOIN shops s ON s.id = o.shop_id
           WHERE o.product_id = ? AND s.active = 1
             AND o.updated_at >= datetime('now', ?)
             AND EXISTS (SELECT 1 FROM shop_delivery_countries d
                         WHERE d.shop_id = s.id AND d.country = ?)""",
        (product_id, f"-{STALE_HOURS} hours", dest)).fetchall()

    by_shop: dict[int, list] = {}
    for r in rows:
        by_shop.setdefault(r["shop_id"], []).append(r)

    result = []
    for shop_id, offers in by_shop.items():
        exact = [o for o in offers if o["country"] == dest]
        home = [o for o in offers if o["country"] == o["home_country"]]
        chosen = (exact or home or [None])[0]
        if chosen is None:
            continue     # shoppen har kun feeds for andre lande end hjemland og kundeland
        price, converted = price_for_country(chosen, chosen, dest, vat, fx)
        unit = None
        if product and product["unit_type"] != "none" and product["unit_quantity"]:
            unit = (price / Decimal(str(product["unit_quantity"]))).quantize(
                Decimal("0.0001") if price < 100 else CENT, ROUND_HALF_UP)
        result.append(PricedOffer(
            shop_id=shop_id, shop_name=chosen["shop_name"], price=price,
            currency=currency_for(dest), source_country=chosen["country"], converted=converted,
            availability=chosen["availability"], url=chosen["url"],
            updated_at=chosen["updated_at"], unit_price=unit))
    result.sort(key=lambda p: (p.price, p.shop_name))
    return result


def lowest_prices(conn, dest: str) -> dict[int, Decimal]:
    """Laveste pris pr. produkt for et land (til produktlisten)."""
    out = {}
    pids = [r[0] for r in conn.execute("SELECT DISTINCT product_id FROM offers")]
    for pid in pids:
        offers = offers_for_product(conn, pid, dest)
        if offers:
            out[pid] = offers[0].price
    return out


def format_money(amount: Decimal, currency: str) -> str:
    q = amount.quantize(CENT, ROUND_HALF_UP)
    whole, _, frac = f"{q:,.2f}".partition(".")
    whole = whole.replace(",", ".")
    s = f"{whole},{frac}"
    return f"€ {s}" if currency == "EUR" else f"{s} {currency}"
