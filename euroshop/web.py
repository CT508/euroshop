"""Simpel webserver til prototypen (kun Pythons standardbibliotek).

I produktion erstattes denne fil af Django-views – import-, match- og prislogikken genbruges uændret.

Offentlige sider:
    /                         produktliste med søgning og laveste pris i valgt land
    /product/<id>             produktside med leverandører sorteret efter pris
    /country?c=IT&next=/...   vælg land (gemmes i cookie)
Admin (login):
    /admin/import             upload af masterkatalog
    /admin/template.csv       CSV-skabelon
    /admin/shops              leverandører, feeds, upload/hentning af feed
    /admin/run/<id>           rapport for én feed-kørsel (inkl. umatchede varer)
    /admin/brands             brand-aliaser
"""

import base64
import hmac
import html
import json
import os
import re
import sqlite3
import tempfile
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from . import db
from .countries import EU_COUNTRIES, country_name, normalize_country, parse_country_list
from .feed_import import (FeedReport, add_feed, create_shop, import_feed, set_brand_aliases,
                          set_delivery_countries)
from .feeds import FeedError, fetch_feed
from .master_import import MAX_UPLOAD_BYTES, ImportReport, import_master_csv, template_csv
from .normalize import display_gtin
from .pricing import format_money, lowest_prices, offers_for_product

UNIT_LABELS = {"ml": "ml", "sheets": "ark", "m2": "m²"}
AVAIL_LABELS = {"in_stock": ("På lager", "ok"), "out_of_stock": ("Ikke på lager", "no"),
                "preorder": ("Forudbestilling", "mid"), "backorder": ("Restordre", "mid"),
                "unknown": ("Ukendt", "mid")}
DEFAULT_COUNTRY = "DK"
MAX_FEED_UPLOAD = 2 * 1024 ** 3

CSS = """
body{font-family:system-ui,-apple-system,sans-serif;max-width:1000px;margin:0 auto;padding:16px;color:#1d1d1f;background:#fafafa}
header{display:flex;gap:16px;align-items:center;flex-wrap:wrap;border-bottom:1px solid #ddd;padding-bottom:12px;margin-bottom:16px}
header a{color:#1d1d1f;text-decoration:none} header strong{font-size:1.3em;margin-right:auto}
header form{margin:0} select{padding:6px;font-size:1em}
table{border-collapse:collapse;width:100%;background:#fff} th,td{text-align:left;padding:8px;border-bottom:1px solid #eee;vertical-align:top}
th{background:#f2f2f2} td.num,th.num{text-align:right;white-space:nowrap} code{background:#f2f2f2;padding:1px 4px;border-radius:3px}
.ok{background:#e8f5e9;border:1px solid #a5d6a7;padding:12px;border-radius:6px;margin:12px 0}
.err{background:#fdecea;border:1px solid #f5a8a0;padding:12px;border-radius:6px;margin:12px 0}
.warn{background:#fff8e1;border:1px solid #ffe082;padding:12px;border-radius:6px;margin:12px 0}
form.box{background:#fff;border:1px solid #ddd;padding:16px;border-radius:6px;margin-bottom:16px}
form.box label{display:block;margin:6px 0}
button,.btn{padding:8px 16px;font-size:1em;cursor:pointer;background:#1d1d1f;color:#fff;border:0;border-radius:6px;text-decoration:none;display:inline-block}
input[type=search]{padding:8px;width:60%} input[type=text],input[type=url]{padding:6px;width:100%;max-width:420px}
.muted{color:#6e6e73;font-size:.9em} .price{font-weight:600;font-size:1.1em}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:.85em}
.badge.ok{background:#e8f5e9;color:#1b5e20;border:0;margin:0;padding:2px 8px}
.badge.no{background:#fdecea;color:#b71c1c} .badge.mid{background:#fff8e1;color:#795548}
.best td{background:#f4fbf4}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def unit_text(row) -> str:
    if row["unit_type"] == "none" or not row["unit_quantity"]:
        return ""
    q = row["unit_quantity"]
    q = int(q) if float(q).is_integer() else q
    return f"{q} {UNIT_LABELS.get(row['unit_type'], '')}"


def country_options(selected: str) -> str:
    items = sorted(EU_COUNTRIES.items(), key=lambda kv: kv[1][0])
    return "".join(f'<option value="{c}"{" selected" if c == selected else ""}>{esc(n)}</option>'
                   for c, (n, _, _) in items)


def render_master_report(r: ImportReport) -> str:
    if r.fatal:
        return f'<div class="err"><strong>Importen blev stoppet:</strong> {esc(r.fatal)}</div>'
    mode = "Prøvekørsel – intet er gemt" if r.dry_run else "Import gennemført"
    cls = "warn" if r.dry_run or r.errors else "ok"
    out = [f'<div class="{cls}"><strong>{mode}</strong> ({esc(r.filename)})<br>'
           f'{r.rows_total} rækker · {r.created} nye · {r.updated} opdateret · {r.failed} afvist</div>']
    if r.errors:
        rows = "".join(f"<tr><td>{e.row}</td><td>{esc(e.message)}</td></tr>" for e in r.errors)
        out.append(f"<h3>Afviste rækker</h3><table><tr><th>Linje</th><th>Fejl</th></tr>{rows}</table>")
    return "".join(out)


def render_feed_report(r: FeedReport) -> str:
    cls = {"ok": "ok", "blocked": "warn"}.get(r.status, "err")
    title = {"ok": "Feed importeret", "blocked": "Feed blokeret af sikringen",
             "failed": "Feed fejlede"}.get(r.status, r.status)
    reasons = "".join(f"<li>{n} × {esc(k)}</li>" for k, n in r.reasons.most_common())
    return (f'<div class="{cls}"><strong>{title}</strong> {esc(r.message)}<br>'
            f'{r.rows_total} rækker · {r.matched} match · {r.offers_saved} tilbud gemt · '
            f'{r.offers_removed} fjernet{"<ul>" + reasons + "</ul>" if reasons else ""}</div>')


class Handler(BaseHTTPRequestHandler):
    db_path: str = ""
    admin_password: str = ""

    # ------------------------------------------------------------------ hjælpere
    def conn(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    def country(self) -> str:
        cookie = self.headers.get("Cookie", "")
        m = re.search(r"(?:^|;\s*)land=([A-Z]{2})", cookie)
        return normalize_country(m.group(1)) if m else DEFAULT_COUNTRY

    def page(self, title: str, body: str) -> bytes:
        c = self.country()
        nxt = esc(self.path)
        return f"""<!DOCTYPE html><html lang="da"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} – Euroshop</title><style>{CSS}</style></head><body>
<header><strong><a href="/">Euroshop</a></strong>
<form method="get" action="/country"><input type="hidden" name="next" value="{nxt}">
<label class="muted">Jeg handler fra <select name="c" onchange="this.form.submit()">{country_options(c)}</select></label>
<noscript><button>Skift</button></noscript></form>
<a href="/admin/shops">Admin</a></header>
{body}</body></html>""".encode("utf-8")

    def send(self, status: int, body: bytes, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location: str, extra=None):
        headers = {"Location": location}
        headers.update(extra or {})
        self.send(303, b"", extra=headers)

    def authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(header[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user, "admin") and hmac.compare_digest(pw, self.admin_password)

    def require_admin(self) -> bool:
        if self.authorized():
            return True
        self.send(401, self.page("Login", "<p>Login påkrævet.</p>"),
                  extra={"WWW-Authenticate": 'Basic realm="Euroshop admin"'})
        return False

    def read_form(self, max_bytes: int) -> tuple[dict, dict] | None:
        """Returnerer (felter, filer) for urlencoded eller multipart. None ved fejl."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            return None
        ctype = self.headers.get("Content-Type", "")
        raw = self.rfile.read(length)
        if ctype.startswith("application/x-www-form-urlencoded"):
            q = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {k: v[-1] for k, v in q.items()}, {}
        if ctype.startswith("multipart/form-data"):
            msg = BytesParser(policy=email_policy).parsebytes(
                b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + raw)
            fields, files = {}, {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if part.get_filename() is not None:
                    files[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
                else:
                    fields[name] = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
            return fields, files
        return None

    def log_message(self, fmt, *args):
        if os.environ.get("EUROSHOP_QUIET") != "1":
            super().log_message(fmt, *args)

    # ------------------------------------------------------------------ routing
    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        path = url.path
        if path == "/":
            return self.product_list(q.get("q", [""])[0])
        if path == "/country":
            c = normalize_country(q.get("c", [""])[0]) or DEFAULT_COUNTRY
            nxt = q.get("next", ["/"])[0]
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/"
            return self.redirect(nxt, {"Set-Cookie": f"land={c}; Path=/; Max-Age=31536000; SameSite=Lax"})
        m = re.fullmatch(r"/product/(\d+)", path)
        if m:
            return self.product_page(int(m.group(1)))
        if path.startswith("/admin") and not self.require_admin():
            return
        if path == "/admin/import":
            return self.send(200, self.page("Import", self.import_form()))
        if path == "/admin/template.csv":
            return self.send(200, template_csv().encode("utf-8-sig"), "text/csv; charset=utf-8",
                             {"Content-Disposition": 'attachment; filename="masterkatalog_skabelon.csv"'})
        if path == "/admin/shops":
            return self.send(200, self.page("Leverandører", self.shops_page()))
        m = re.fullmatch(r"/admin/run/(\d+)", path)
        if m:
            return self.run_page(int(m.group(1)))
        if path == "/admin/brands":
            return self.send(200, self.page("Brand-aliaser", self.brands_page()))
        self.send(404, self.page("Ikke fundet", "<p>Siden findes ikke.</p>"))

    def do_POST(self):
        path = urlparse(self.path).path
        if not path.startswith("/admin"):
            return self.send(404, self.page("Ikke fundet", "<p>Siden findes ikke.</p>"))
        if not self.require_admin():
            return
        if path == "/admin/import":
            return self.post_master_import()
        if path == "/admin/shops/new":
            return self.post_new_shop()
        if path == "/admin/feeds/new":
            return self.post_new_feed()
        m = re.fullmatch(r"/admin/feeds/(\d+)/(upload|fetch)", path)
        if m:
            return self.post_feed_run(int(m.group(1)), m.group(2))
        m = re.fullmatch(r"/admin/shops/(\d+)/delivery", path)
        if m:
            return self.post_delivery(int(m.group(1)))
        if path == "/admin/brands":
            return self.post_brands()
        self.send(404, self.page("Ikke fundet", "<p>Siden findes ikke.</p>"))

    # ------------------------------------------------------------------ offentlige sider
    def product_list(self, q: str):
        conn = self.conn()
        country = self.country()
        sql, args = "SELECT * FROM products", []
        if q.strip():
            like = f"%{q.strip()}%"
            sql += """ WHERE title LIKE ? OR brand LIKE ?
                       OR id IN (SELECT product_id FROM product_mpns WHERE mpn_raw LIKE ? OR mpn_norm LIKE ?)
                       OR id IN (SELECT product_id FROM product_gtins WHERE gtin LIKE ?)"""
            args = [like, like, like, like.upper().replace(" ", "").replace("-", ""), like]
        rows = conn.execute(sql + " ORDER BY category, title LIMIT 500", args).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        lows = lowest_prices(conn, country)
        cur = EU_COUNTRIES[country][2]
        body = [f"""<form method="get"><input type="search" name="q" value="{esc(q)}"
                 placeholder="Søg på titel, producentnummer eller EAN"> <button>Søg</button></form>
                 <p class="muted">{len(rows)} af {total} produkter · priser for {esc(country_name(country))},
                 inkl. moms, ekskl. fragt</p>"""]
        if rows:
            trs = "".join(
                f'<tr><td><a href="/product/{r["id"]}">{esc(r["title"])}</a></td>'
                f'<td>{esc(r["category"])}</td><td>{esc(unit_text(r))}</td>'
                f'<td class="num">{("fra <span class=price>" + esc(format_money(lows[r["id"]], cur)) + "</span>") if r["id"] in lows else "<span class=muted>ingen tilbud</span>"}</td></tr>'
                for r in rows)
            body.append("<table><tr><th>Produkt</th><th>Kategori</th><th>Indhold</th>"
                        f"<th class=num>Laveste pris</th></tr>{trs}</table>")
        else:
            body.append('<p>Ingen produkter. Importér et masterkatalog under <a href="/admin/import">Admin</a>.</p>')
        self.send(200, self.page("Produkter", "".join(body)))

    def product_page(self, pid: int):
        conn = self.conn()
        country = self.country()
        p = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not p:
            return self.send(404, self.page("Ikke fundet", "<p>Produktet findes ikke.</p>"))
        mpns = [r[0] for r in conn.execute(
            "SELECT mpn_raw FROM product_mpns WHERE product_id=? ORDER BY id", (pid,))]
        gtins = [display_gtin(r[0]) for r in conn.execute(
            "SELECT gtin FROM product_gtins WHERE product_id=? ORDER BY rowid", (pid,))]
        imgs = [r[0] for r in conn.execute(
            "SELECT url FROM product_images WHERE product_id=? ORDER BY position", (pid,))]
        offers = offers_for_product(conn, pid, country)
        unit_label = UNIT_LABELS.get(p["unit_type"])

        img_html = "".join(f'<img src="{esc(u)}" alt="" style="max-width:220px;margin-right:8px">' for u in imgs)
        if offers:
            rows = []
            for i, o in enumerate(offers):
                label, cls = AVAIL_LABELS.get(o.availability, AVAIL_LABELS["unknown"])
                unit = (f'{esc(format_money(o.unit_price, o.currency))}/{unit_label}'
                        if o.unit_price is not None and unit_label else "")
                origin = (f'<br><span class="muted">omregnet fra {esc(country_name(o.source_country))}-pris</span>'
                          if o.converted else "")
                link = (f'<a class="btn" href="{esc(o.url)}" rel="nofollow sponsored noopener" '
                        f'target="_blank">Til butik</a>' if o.url else "")
                rows.append(
                    f'<tr class="{"best" if i == 0 else ""}"><td><strong>{esc(o.shop_name)}</strong>{origin}</td>'
                    f'<td class="num"><span class="price">{esc(format_money(o.price, o.currency))}</span></td>'
                    f'<td class="num muted">{unit}</td>'
                    f'<td><span class="badge {cls}">{label}</span></td>'
                    f'<td class="muted">{esc(o.updated_at[:16])}</td><td>{link}</td></tr>')
            offers_html = (
                "<table><tr><th>Leverandør</th><th class=num>Pris</th><th class=num>Enhedspris</th>"
                "<th>Lager</th><th>Opdateret (UTC)</th><th></th></tr>" + "".join(rows) + "</table>")
        else:
            offers_html = f"<p>Ingen leverandører leverer dette produkt til {esc(country_name(country))} lige nu.</p>"

        body = f"""<h1>{esc(p['title'])}</h1>{img_html}
        <h2>Priser i {esc(country_name(country))}</h2>
        <p class="muted">Alle priser er inkl. moms i {esc(country_name(country))} og <strong>ekskl. fragt</strong>.
        Kun leverandører, der leverer til {esc(country_name(country))}, vises. Sorteret efter pris.
        Beregnede priser er omregnet med {esc(country_name(country))}s moms og ECB-valutakurser;
        den endelige pris står hos butikken.</p>
        {offers_html}
        <h2>Produktdata</h2>
        <table>
          <tr><th>Brand</th><td>{esc(p['brand'])}</td></tr>
          <tr><th>Producentnumre</th><td>{''.join(f'<code>{esc(m)}</code> ' for m in mpns)}</td></tr>
          <tr><th>EAN</th><td>{''.join(f'<code>{esc(g)}</code> ' for g in gtins) or '–'}</td></tr>
          <tr><th>Kategori</th><td>{esc(p['category'])}</td></tr>
          <tr><th>Indhold</th><td>{esc(unit_text(p)) or '–'}</td></tr>
        </table>
        <p>{esc(p['description'])}</p>"""
        self.send(200, self.page(p["title"], body))

    # ------------------------------------------------------------------ admin: masterkatalog
    def import_form(self, result_html: str = "") -> str:
        return f"""<h1>Importér masterkatalog</h1>{admin_nav()}
        <form class="box" method="post" action="/admin/import" enctype="multipart/form-data">
          <p><input type="file" name="file" accept=".csv,text/csv" required></p>
          <label><input type="checkbox" name="dry_run" value="1" checked> Prøvekørsel (tjek filen uden at gemme)</label>
          <p><button type="submit">Upload</button></p>
        </form>
        <p><a href="/admin/template.csv">Download CSV-skabelon</a> ·
           Kolonner: <code>brand</code>, <code>mpns</code>, <code>title</code> (påkrævet),
           <code>eans</code>, <code>category</code>, <code>unit_type</code> (ml/sheets/m2/none),
           <code>unit_quantity</code>, <code>description</code>, <code>image_urls</code>.
           Flere værdier i én celle adskilles med <code>|</code>. Maks 3 EAN og 5 producentnumre.</p>
        {result_html}"""

    def post_master_import(self):
        form = self.read_form(MAX_UPLOAD_BYTES + 1024 * 1024)
        if not form or "file" not in form[1] or not form[1]["file"][1]:
            return self.send(400, self.page("Import", self.import_form('<div class="err">Vælg en CSV-fil (maks 50 MB).</div>')))
        fields, files = form
        filename, data = files["file"]
        report = import_master_csv(self.conn(), data, filename=filename, dry_run="dry_run" in fields)
        self.send(200, self.page("Import", self.import_form(render_master_report(report))))

    # ------------------------------------------------------------------ admin: leverandører
    def shops_page(self, notice: str = "") -> str:
        conn = self.conn()
        shops = conn.execute("SELECT * FROM shops ORDER BY name").fetchall()
        parts = [f"<h1>Leverandører</h1>{admin_nav()}{notice}"]
        for s in shops:
            delivery = [r[0] for r in conn.execute(
                "SELECT country FROM shop_delivery_countries WHERE shop_id=? ORDER BY country", (s["id"],))]
            feeds = conn.execute("SELECT * FROM shop_feeds WHERE shop_id=? ORDER BY id", (s["id"],)).fetchall()
            feed_rows = []
            for f in feeds:
                last = conn.execute(
                    "SELECT * FROM feed_runs WHERE feed_id=? ORDER BY id DESC LIMIT 1", (f["id"],)).fetchone()
                n_offers = conn.execute("SELECT COUNT(*) FROM offers WHERE feed_id=?", (f["id"],)).fetchone()[0]
                last_html = (f'<a href="/admin/run/{last["id"]}">{esc(last["status"])}</a> '
                             f'<span class="muted">{esc((last["finished_at"] or last["started_at"])[:16])} · '
                             f'{last["rows_total"]} rækker, {last["matched"]} match</span>') if last else "–"
                fetch_btn = (f'<form method="post" action="/admin/feeds/{f["id"]}/fetch" style="display:inline">'
                             f'<button>Hent fra URL nu</button></form>') if f["url"] else ""
                feed_rows.append(
                    f'<tr><td>#{f["id"]} · {esc(country_name(f["country"]))}<br>'
                    f'<span class="muted">{esc(f["url"] or "ingen URL – upload fil")}</span></td>'
                    f'<td>{n_offers} tilbud</td><td>{last_html}</td><td>{fetch_btn}'
                    f'<form method="post" action="/admin/feeds/{f["id"]}/upload" enctype="multipart/form-data">'
                    f'<input type="file" name="file" required> <button>Upload feedfil</button></form></td></tr>')
            parts.append(f"""<form class="box" method="post" action="/admin/shops/{s['id']}/delivery">
              <h2>{esc(s['name'])} <span class="muted">#{s['id']} · {esc(country_name(s['home_country']))}
              · {"OSS (køberlandets moms)" if s['oss'] else "egen moms til alle lande"}</span></h2>
              <label>Leverer til (landekoder eller ALL):
              <input type="text" name="delivery" value="{esc(', '.join(delivery))}"></label>
              <button>Gem leveringslande</button></form>
              <table><tr><th>Feed</th><th>Tilbud</th><th>Sidste kørsel</th><th></th></tr>
              {''.join(feed_rows) or '<tr><td colspan=4 class=muted>Ingen feeds endnu</td></tr>'}</table><br>""")

        shop_opts = "".join(f'<option value="{s["id"]}">{esc(s["name"])}</option>' for s in shops)
        parts.append(f"""<h2>Opret leverandør</h2>
        <form class="box" method="post" action="/admin/shops/new">
          <label>Navn <input type="text" name="name" required></label>
          <label>Hjemland <select name="country">{country_options("DK")}</select></label>
          <label>Leverer til <input type="text" name="delivery" placeholder="DK, SE, DE eller ALL"></label>
          <label><input type="checkbox" name="oss" value="1" checked> Opkræver køberlandets moms (OSS)</label>
          <label><input type="checkbox" name="b2b" value="1"> Sælger til virksomheder (B2B)</label>
          <button>Opret</button></form>""")
        if shops:
            parts.append(f"""<h2>Tilføj feed</h2>
            <form class="box" method="post" action="/admin/feeds/new">
              <label>Leverandør <select name="shop_id">{shop_opts}</select></label>
              <label>Priserne gælder for <select name="country">{country_options("DK")}</select></label>
              <label>Feed-URL (valgfri) <input type="url" name="url" placeholder="https://..."></label>
              <button>Tilføj feed</button></form>""")
        return "".join(parts)

    def post_new_shop(self):
        form = self.read_form(64 * 1024)
        if not form:
            return self.redirect("/admin/shops")
        f = form[0]
        try:
            create_shop(self.conn(), f.get("name", ""), f.get("country", ""), f.get("delivery", ""),
                        oss="oss" in f, b2b="b2b" in f)
        except ValueError as exc:
            return self.send(400, self.page("Leverandører", self.shops_page(f'<div class="err">{esc(exc)}</div>')))
        self.redirect("/admin/shops")

    def post_new_feed(self):
        form = self.read_form(64 * 1024)
        if not form:
            return self.redirect("/admin/shops")
        f = form[0]
        try:
            add_feed(self.conn(), int(f.get("shop_id", 0)), f.get("country", ""), f.get("url") or None)
        except (ValueError, sqlite3.IntegrityError) as exc:
            return self.send(400, self.page("Leverandører", self.shops_page(f'<div class="err">{esc(exc)}</div>')))
        self.redirect("/admin/shops")

    def post_delivery(self, shop_id: int):
        form = self.read_form(64 * 1024)
        if form:
            set_delivery_countries(self.conn(), shop_id, parse_country_list(form[0].get("delivery", "")))
        self.redirect("/admin/shops")

    def post_feed_run(self, feed_id: int, mode: str):
        conn = self.conn()
        feed = conn.execute("SELECT * FROM shop_feeds WHERE id=?", (feed_id,)).fetchone()
        if not feed:
            return self.send(404, self.page("Ikke fundet", "<p>Feedet findes ikke.</p>"))
        tmp = None
        try:
            if mode == "upload":
                form = self.read_form(MAX_FEED_UPLOAD)
                if not form or "file" not in form[1] or not form[1]["file"][1]:
                    return self.send(400, self.page("Leverandører", self.shops_page('<div class="err">Vælg en feedfil.</div>')))
                fd, tmp = tempfile.mkstemp(suffix=".feed")
                with os.fdopen(fd, "wb") as out:
                    out.write(form[1]["file"][1])
            else:
                self.read_form(64 * 1024)
                tmp = fetch_feed(feed["url"])
            report = import_feed(conn, feed_id, tmp)
            notice = render_feed_report(report)
        except FeedError as exc:
            conn.execute("INSERT INTO feed_runs (feed_id, status, message, finished_at) "
                         "VALUES (?, 'failed', ?, datetime('now'))", (feed_id, f"Hentning fejlede: {exc}"))
            notice = f'<div class="err"><strong>Feed fejlede:</strong> {esc(exc)}</div>'
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        self.send(200, self.page("Leverandører", self.shops_page(notice)))

    def run_page(self, run_id: int):
        conn = self.conn()
        r = conn.execute(
            """SELECT r.*, f.country, s.name AS shop_name FROM feed_runs r
               JOIN shop_feeds f ON f.id=r.feed_id JOIN shops s ON s.id=f.shop_id WHERE r.id=?""",
            (run_id,)).fetchone()
        if not r:
            return self.send(404, self.page("Ikke fundet", "<p>Kørslen findes ikke.</p>"))
        reasons = json.loads(r["reasons_json"] or "{}")
        unmatched = json.loads(r["unmatched_json"] or "[]")
        reason_rows = "".join(f"<tr><td>{esc(k)}</td><td class=num>{v}</td></tr>" for k, v in reasons.items())
        um_rows = "".join(
            f"<tr><td>{esc(u['id'])}</td><td>{esc(u['title'])}</td><td>{esc(u['brand'])}</td>"
            f"<td><code>{esc(u['gtin'])}</code></td><td><code>{esc(u['mpn'])}</code></td></tr>" for u in unmatched)
        body = f"""<h1>Feed-kørsel #{r['id']}</h1>{admin_nav()}
        <p><strong>{esc(r['shop_name'])}</strong> · {esc(country_name(r['country']))}-feed ·
        status <strong>{esc(r['status'])}</strong> · {esc(r['started_at'])}</p>
        {f'<div class="warn">{esc(r["message"])}</div>' if r['message'] else ''}
        <p>{r['rows_total']} rækker · {r['matched']} match · {r['offers_saved']} tilbud gemt · {r['offers_removed']} fjernet</p>
        <h2>Rækker der ikke blev brugt</h2>
        <table><tr><th>Årsag</th><th class=num>Antal</th></tr>{reason_rows or '<tr><td colspan=2>Ingen</td></tr>'}</table>
        <h2>Eksempler på varer uden match ({len(unmatched)})</h2>
        <p class="muted">Kandidater til nye masterprodukter. Matcher en vare kun via producentnummer, men brandet
        hedder noget andet i feedet, så tilføj et <a href="/admin/brands">brand-alias</a>.</p>
        <table><tr><th>Feed-id</th><th>Titel</th><th>Brand</th><th>EAN</th><th>Producentnr.</th></tr>{um_rows}</table>"""
        self.send(200, self.page(f"Kørsel {run_id}", body))

    # ------------------------------------------------------------------ admin: brands
    def brands_page(self, notice: str = "", text: str | None = None) -> str:
        if text is None:
            rows = self.conn().execute("SELECT alias_norm, brand_norm FROM brand_aliases ORDER BY brand_norm, alias_norm")
            text = "\n".join(f"{a} = {b}" for a, b in rows)
        return f"""<h1>Brand-aliaser</h1>{admin_nav()}{notice}
        <p>Feeds skriver ofte brandet anderledes end masterkataloget, f.eks. <code>EpsonPrinter</code> i stedet for
        <code>Epson</code>. Det har kun betydning for match på producentnummer, ikke for match på EAN.
        Én linje pr. alias: <code>alias = brand</code>. Store og små bogstaver er ligegyldige.</p>
        <form class="box" method="post" action="/admin/brands">
          <textarea name="aliases" rows="12" style="width:100%;font-family:monospace">{esc(text)}</textarea>
          <p><button>Gem</button></p></form>"""

    def post_brands(self):
        form = self.read_form(256 * 1024)
        text = form[0].get("aliases", "") if form else ""
        errors = set_brand_aliases(self.conn(), text)
        notice = ('<div class="err">' + "<br>".join(esc(e) for e in errors) + "</div>") if errors \
            else '<div class="ok">Gemt. Aliaserne bruges ved næste feed-import.</div>'
        self.send(200, self.page("Brand-aliaser", self.brands_page(notice, text if errors else None)))


def admin_nav() -> str:
    return ('<p><a href="/admin/shops">Leverandører</a> · <a href="/admin/import">Masterkatalog</a> · '
            '<a href="/admin/brands">Brand-aliaser</a></p>')


def serve(host: str = "127.0.0.1", port: int = 8000, db_path: str | None = None):
    Handler.db_path = db_path or db.default_db_path()
    Handler.admin_password = os.environ.get("EUROSHOP_ADMIN_PASSWORD", "")
    if not Handler.admin_password:
        Handler.admin_password = "admin"
        print("ADVARSEL: EUROSHOP_ADMIN_PASSWORD er ikke sat – bruger 'admin'. Kun til test!")
    db.connect(Handler.db_path).close()
    httpd = ThreadingHTTPServer((host, port), Handler)
    print(f"Euroshop kører på http://{host}:{port}  (database: {Handler.db_path})")
    httpd.serve_forever()
