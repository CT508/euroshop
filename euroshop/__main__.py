"""Kommandolinje:

    python -m euroshop import-master FIL.csv [--dry-run]
    python -m euroshop add-shop "Navn" --country DK --delivery "DK,SE,DE" [--no-oss] [--b2b]
    python -m euroshop add-feed SHOP_ID --country DK [--url https://...]
    python -m euroshop import-feed FEED_ID (--file STI | --fetch)
    python -m euroshop nightly                   # ECB-kurser + alle feeds (cronjob om natten)
    python -m euroshop update-fx                 # kun ECB-kurser
    python -m euroshop prices PRODUKT_ID --country IT
    python -m euroshop serve [--host 127.0.0.1] [--port 8000]

Alle kommandoer tager --db STI (ellers EUROSHOP_DB eller ./euroshop.db).
"""

import argparse
import sys

from . import db
from .feed_import import add_feed, create_shop, import_feed
from .master_import import import_master_csv
from .nightly import run_all, run_feed, update_fx_rates
from .pricing import format_money, offers_for_product


def _print_feed_report(r) -> None:
    print(f"[{r.status.upper()}] {r.rows_total} rækker, {r.matched} match, "
          f"{r.offers_saved} tilbud gemt, {r.offers_removed} fjernet")
    if r.message:
        print(f"  {r.message}")
    for reason, n in r.reasons.most_common():
        print(f"  {n:>7}  {reason}")


def _print_outcome(o) -> int:
    if o.report is not None:
        _print_feed_report(o.report)
    else:
        print(f"[{o.status.upper()}] feed {o.feed_id}: {o.message}")
    return 0 if o.status in ("ok", "unchanged") else 1


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="euroshop")
    p.add_argument("--db")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("import-master", help="Importér masterkatalog fra CSV")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("add-shop", help="Opret leverandør")
    s.add_argument("name")
    s.add_argument("--country", required=True, help="Hjemland, f.eks. DK")
    s.add_argument("--delivery", default="", help="Leveringslande, f.eks. 'DK,SE,DE' eller 'ALL'")
    s.add_argument("--no-oss", action="store_true", help="Shoppen opkræver egen moms til alle lande")
    s.add_argument("--b2b", action="store_true")
    s.add_argument("--website")

    s = sub.add_parser("add-feed", help="Tilføj feed til leverandør")
    s.add_argument("shop_id", type=int)
    s.add_argument("--country", required=True, help="Landet feedets priser gælder for")
    s.add_argument("--url")

    s = sub.add_parser("import-feed", help="Importér ét feed")
    s.add_argument("feed_id", type=int)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--file")
    g.add_argument("--fetch", action="store_true")

    sub.add_parser("nightly", help="Natkørsel: ECB-kurser + alle feeds")
    sub.add_parser("fetch-all", help="Hent og importér alle aktive feeds (uden ECB)")
    sub.add_parser("update-fx", help="Hent dagens ECB-valutakurser")

    s = sub.add_parser("prices", help="Vis priser for et produkt i et land")
    s.add_argument("product_id", type=int)
    s.add_argument("--country", default="DK")

    s = sub.add_parser("serve", help="Start webserveren")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)

    a = p.parse_args(argv)

    if a.cmd == "serve":
        from .web import serve
        serve(a.host, a.port, a.db)
        return 0

    conn = db.connect(a.db)

    if a.cmd == "import-master":
        with open(a.file, "rb") as f:
            r = import_master_csv(conn, f.read(), filename=a.file, dry_run=a.dry_run)
        if r.fatal:
            print(f"STOPPET: {r.fatal}")
            return 2
        mode = "PRØVEKØRSEL (intet gemt)" if r.dry_run else "IMPORT"
        print(f"{mode}: {r.rows_total} rækker, {r.created} nye, {r.updated} opdateret, {r.failed} afvist")
        for e in r.errors:
            print(f"  linje {e.row}: {e.message}")
        return 1 if r.errors else 0

    if a.cmd == "add-shop":
        sid = create_shop(conn, a.name, a.country, a.delivery, oss=not a.no_oss, b2b=a.b2b,
                          website=a.website)
        print(f"Leverandør oprettet med id {sid}")
        return 0

    if a.cmd == "add-feed":
        fid = add_feed(conn, a.shop_id, a.country, a.url)
        print(f"Feed oprettet med id {fid}")
        return 0

    if a.cmd == "import-feed":
        return _print_outcome(run_feed(conn, a.feed_id, None if a.fetch else a.file))

    if a.cmd == "update-fx":
        print(update_fx_rates(conn))
        return 0

    if a.cmd in ("nightly", "fetch-all"):
        if a.cmd == "nightly":
            print(update_fx_rates(conn))
        outcomes = run_all(conn)
        failed = [o for o in outcomes if o.status not in ("ok", "unchanged")]
        print(f"Færdig: {len(outcomes)} feeds, {len(failed)} med problemer")
        return 1 if failed else 0

    if a.cmd == "prices":
        offers = offers_for_product(conn, a.product_id, a.country.upper())
        if not offers:
            print("Ingen tilbud")
        for o in offers:
            mark = " (beregnet)" if o.converted else ""
            print(f"{format_money(o.price, o.currency):>16}  {o.shop_name}  "
                  f"[{o.availability}] fra {o.source_country}-feed{mark}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
