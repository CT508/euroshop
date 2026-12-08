"""Simpel webserver til prototypen (kun Pythons standardbibliotek).

I produktion erstattes denne fil af Django-views – import-logikken genbruges uændret.

Sider:
    /                     produktliste med søgning
    /product/<id>         produktside
    /admin/import         upload af masterkatalog (kræver login)
    /admin/template.csv   CSV-skabelon
"""

import base64
import hmac
import html
import os
import re
import sqlite3
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import db
from .master_import import MAX_UPLOAD_BYTES, ImportReport, import_master_csv, template_csv
from .normalize import display_gtin

UNIT_LABELS = {"ml": "ml", "sheets": "ark", "m2": "m²"}

CSS = """
body{font-family:system-ui,-apple-system,sans-serif;max-width:960px;margin:0 auto;padding:16px;color:#1d1d1f;background:#fafafa}
header{display:flex;gap:16px;align-items:center;border-bottom:1px solid #ddd;padding-bottom:12px;margin-bottom:16px}
header a{color:#1d1d1f;text-decoration:none} header strong{font-size:1.3em;margin-right:auto}
table{border-collapse:collapse;width:100%;background:#fff} th,td{text-align:left;padding:8px;border-bottom:1px solid #eee;vertical-align:top}
th{background:#f2f2f2} code{background:#f2f2f2;padding:1px 4px;border-radius:3px}
.ok{background:#e8f5e9;border:1px solid #a5d6a7;padding:12px;border-radius:6px}
.err{background:#fdecea;border:1px solid #f5a8a0;padding:12px;border-radius:6px}
.warn{background:#fff8e1;border:1px solid #ffe082;padding:12px;border-radius:6px}
form.box{background:#fff;border:1px solid #ddd;padding:16px;border-radius:6px}
button{padding:8px 16px;font-size:1em;cursor:pointer} input[type=search]{padding:8px;width:60%}
.muted{color:#6e6e73}
"""


def esc(v) -> str:
    return html.escape("" if v is None else str(v))


def page(title: str, body: str) -> bytes:
    return f"""<!DOCTYPE html><html lang="da"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} – Euroshop</title><style>{CSS}</style></head><body>
<header><strong><a href="/">Euroshop</a></strong><a href="/">Produkter</a><a href="/admin/import">Admin: import</a></header>
{body}</body></html>""".encode("utf-8")


def unit_text(row) -> str:
    if row["unit_type"] == "none" or not row["unit_quantity"]:
        return ""
    q = row["unit_quantity"]
    q = int(q) if float(q).is_integer() else q
    return f"{q} {UNIT_LABELS.get(row['unit_type'], '')}"


def render_report(r: ImportReport) -> str:
    if r.fatal:
        return f'<div class="err"><strong>Importen blev stoppet:</strong> {esc(r.fatal)}</div>'
    mode = "Prøvekørsel – intet er gemt" if r.dry_run else "Import gennemført"
    cls = "warn" if r.dry_run or r.errors else "ok"
    out = [f'<div class="{cls}"><strong>{mode}</strong> ({esc(r.filename)})<br>'
           f'{r.rows_total} rækker · {r.created} nye · {r.updated} opdateret · '
           f'{r.failed} afvist</div>']
    if r.errors:
        rows = "".join(f"<tr><td>{e.row}</td><td>{esc(e.message)}</td></tr>" for e in r.errors)
        out.append(f"<h3>Afviste rækker</h3><table><tr><th>Linje</th><th>Fejl</th></tr>{rows}</table>")
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    db_path: str = ""
    admin_password: str = ""

    # ---------- hjælpere ----------
    def conn(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    def send(self, status: int, body: bytes, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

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
        self.send(401, page("Login", "<p>Login påkrævet.</p>"),
                  extra={"WWW-Authenticate": 'Basic realm="Euroshop admin"'})
        return False

    def log_message(self, fmt, *args):  # mindre støj i terminalen
        if os.environ.get("EUROSHOP_QUIET") != "1":
            super().log_message(fmt, *args)

    # ---------- GET ----------
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return self.product_list(parse_qs(url.query).get("q", [""])[0])
        m = re.fullmatch(r"/product/(\d+)", url.path)
        if m:
            return self.product_page(int(m.group(1)))
        if url.path == "/admin/import":
            if self.require_admin():
                self.send(200, page("Import", self.import_form()))
            return
        if url.path == "/admin/template.csv":
            if self.require_admin():
                self.send(200, template_csv().encode("utf-8-sig"), "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="masterkatalog_skabelon.csv"'})
            return
        self.send(404, page("Ikke fundet", "<p>Siden findes ikke.</p>"))

    def product_list(self, q: str):
        conn = self.conn()
        sql = "SELECT * FROM products"
        args = []
        if q.strip():
            like = f"%{q.strip()}%"
            sql += """ WHERE title LIKE ? OR brand LIKE ? OR id IN
                       (SELECT product_id FROM product_mpns WHERE mpn_raw LIKE ? OR mpn_norm LIKE ?)
                       OR id IN (SELECT product_id FROM product_gtins WHERE gtin LIKE ?)"""
            args = [like, like, like, like.upper().replace(" ", "").replace("-", ""), like]
        rows = conn.execute(sql + " ORDER BY category, title LIMIT 500", args).fetchall()
        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        body = [f"""<form method="get"><input type="search" name="q" value="{esc(q)}"
                 placeholder="Søg på titel, producentnummer eller EAN"> <button>Søg</button></form>
                 <p class="muted">{len(rows)} af {total} masterprodukter</p>"""]
        if rows:
            trs = "".join(
                f'<tr><td><a href="/product/{r["id"]}">{esc(r["title"])}</a></td>'
                f'<td>{esc(r["brand"])}</td><td>{esc(r["category"])}</td><td>{esc(unit_text(r))}</td></tr>'
                for r in rows)
            body.append(f"<table><tr><th>Produkt</th><th>Brand</th><th>Kategori</th><th>Indhold</th></tr>{trs}</table>")
        else:
            body.append('<p>Ingen produkter endnu. Importér et masterkatalog under <a href="/admin/import">Admin</a>.</p>')
        self.send(200, page("Produkter", "".join(body)))

    def product_page(self, pid: int):
        conn = self.conn()
        p = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not p:
            return self.send(404, page("Ikke fundet", "<p>Produktet findes ikke.</p>"))
        mpns = [r["mpn_raw"] for r in conn.execute(
            "SELECT mpn_raw FROM product_mpns WHERE product_id=? ORDER BY id", (pid,))]
        gtins = [display_gtin(r["gtin"]) for r in conn.execute(
            "SELECT gtin FROM product_gtins WHERE product_id=? ORDER BY rowid", (pid,))]
        imgs = [r["url"] for r in conn.execute(
            "SELECT url FROM product_images WHERE product_id=? ORDER BY position", (pid,))]
        img_html = "".join(f'<img src="{esc(u)}" alt="" style="max-width:200px;margin-right:8px">' for u in imgs)
        body = f"""<h1>{esc(p['title'])}</h1>{img_html}
        <table>
          <tr><th>Brand</th><td>{esc(p['brand'])}</td></tr>
          <tr><th>Producentnumre</th><td>{''.join(f'<code>{esc(m)}</code> ' for m in mpns)}</td></tr>
          <tr><th>EAN</th><td>{''.join(f'<code>{esc(g)}</code> ' for g in gtins) or '–'}</td></tr>
          <tr><th>Kategori</th><td>{esc(p['category'])}</td></tr>
          <tr><th>Indhold</th><td>{esc(unit_text(p)) or '–'}</td></tr>
        </table>
        <p>{esc(p['description'])}</p>
        <h2>Priser</h2><p class="muted">Leverandørpriser vises her, når feed-import er bygget (næste trin).</p>"""
        self.send(200, page(p["title"], body))

    def import_form(self, result_html: str = "") -> str:
        return f"""<h1>Importér masterkatalog</h1>
        <form class="box" method="post" action="/admin/import" enctype="multipart/form-data">
          <p><input type="file" name="file" accept=".csv,text/csv" required></p>
          <p><label><input type="checkbox" name="dry_run" value="1" checked>
             Prøvekørsel (tjek filen uden at gemme)</label></p>
          <button type="submit">Upload</button>
        </form>
        <p><a href="/admin/template.csv">Download CSV-skabelon</a> ·
           Kolonner: <code>brand</code>, <code>mpns</code>, <code>title</code> (påkrævet),
           <code>eans</code>, <code>category</code>, <code>unit_type</code> (ml/sheets/m2/none),
           <code>unit_quantity</code>, <code>description</code>, <code>image_urls</code>.
           Flere værdier i én celle adskilles med <code>|</code>. Maks 3 EAN og 5 producentnumre.</p>
        {result_html}"""

    # ---------- POST ----------
    def do_POST(self):
        if urlparse(self.path).path != "/admin/import":
            return self.send(404, page("Ikke fundet", "<p>Siden findes ikke.</p>"))
        if not self.require_admin():
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_UPLOAD_BYTES + 1024 * 1024:
            return self.send(413, page("Import", self.import_form(
                '<div class="err">Filen mangler eller er for stor (maks 50 MB).</div>')))
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            return self.send(400, page("Import", self.import_form('<div class="err">Forkert formular.</div>')))
        raw = self.rfile.read(length)
        msg = BytesParser(policy=email_policy).parsebytes(
            b"Content-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + raw)
        file_data, filename, dry_run = None, "", False
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if name == "file":
                file_data = part.get_payload(decode=True) or b""
                filename = part.get_filename() or "upload.csv"
            elif name == "dry_run":
                dry_run = True
        if not file_data:
            return self.send(400, page("Import", self.import_form('<div class="err">Vælg en CSV-fil.</div>')))
        report = import_master_csv(self.conn(), file_data, filename=filename, dry_run=dry_run)
        self.send(200, page("Import", self.import_form(render_report(report))))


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
