"""Læsning af leverandørfeeds (Google Merchant-format).

Understøtter:
  * RSS 2.0 med g:-namespace (det mest almindelige, f.eks. grafisk-handel.dk)
  * Atom med g:-namespace
  * CSV/TSV med Google-kolonnenavne (id, title, price, gtin, mpn, brand, ...)

Filen læses løbende (streaming), så et feed på flere hundrede MB ikke fylder hukommelsen.
XML læses sikkert: ingen eksterne entiteter, ingen netværk, DOCTYPE med ENTITY afvises.
"""

import csv
import gzip
import ipaddress
import os
import re
import shutil
import socket
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterator
from urllib.parse import urlparse

from lxml import etree

G_NS = "http://base.google.com/ns/1.0"
ATOM_NS = "http://www.w3.org/2005/Atom"
MULTI_FIELDS = {"additional_image_link", "shipping", "product_detail"}
AVAILABILITY = {
    "in_stock": "in_stock", "in stock": "in_stock", "instock": "in_stock",
    "out_of_stock": "out_of_stock", "out of stock": "out_of_stock", "outofstock": "out_of_stock",
    "preorder": "preorder", "pre-order": "preorder",
    "backorder": "backorder", "available for order": "backorder",
}
MAX_FEED_BYTES = 2 * 1024 ** 3      # 2 GB efter udpakning
FETCH_TIMEOUT = 120


class FeedError(Exception):
    """Fejl der gør hele feedet ubrugeligt (ødelagt fil, forkert format, ...)."""


# --------------------------------------------------------------------------- priser

@dataclass
class Money:
    amount: Decimal
    currency: str | None


_CURRENCY_RE = re.compile(r"\b([A-Z]{3})\b")
_SYMBOLS = {"€": "EUR", "kr": None, "zł": "PLN", "Kč": "CZK", "Ft": "HUF", "lei": "RON"}


def parse_price(raw: str | None) -> Money | None:
    """'1299.00 DKK', '1.299,00 DKK', '1299,00', 'EUR 12.50', '€12,50' -> Money. None hvis ugyldig."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    currency = None
    m = _CURRENCY_RE.search(s.upper())
    if m:
        currency = m.group(1)
    else:
        for sym, cur in _SYMBOLS.items():
            if sym in s:
                currency = cur
                break
    num = re.sub(r"[^0-9,.\-]", "", s)
    if not num or num in "-.,":
        return None
    if "," in num and "." in num:
        # Det sidste skilletegn er decimaltegnet: 1.299,00 eller 1,299.00
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        # 1,299 (tusindtal) vs 12,50 (decimal): to cifre efter komma = decimal
        num = num.replace(",", ".") if len(tail) != 3 else num.replace(",", "")
    elif num.count(".") > 1:
        num = num.replace(".", "")
    try:
        amount = Decimal(num)
    except InvalidOperation:
        return None
    if amount <= 0:
        return None
    return Money(amount.quantize(Decimal("0.01")), currency)


def sale_is_active(effective: str | None, now: datetime | None = None) -> bool:
    """g:sale_price_effective_date = '2026-12-01T00:00+0100/2026-12-24T23:59+0100'."""
    if not effective or "/" not in effective:
        return True
    now = now or datetime.now(timezone.utc)
    start_s, _, end_s = effective.partition("/")

    def parse(s):
        s = s.strip()
        for fmt in ("%Y-%m-%dT%H:%M%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
            try:
                d = datetime.strptime(s, fmt)
                return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        return None

    start, end = parse(start_s), parse(end_s)
    if start and now < start:
        return False
    if end and now > end:
        return False
    return True


def normalize_availability(raw: str | None) -> str:
    return AVAILABILITY.get((raw or "").strip().lower(), "unknown")


# --------------------------------------------------------------------------- parsing

def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _sniff(path: str) -> str:
    with open(path, "rb") as f:
        head = f.read(8192)
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not text:
        raise FeedError("Feedet er tomt")
    if text.startswith(b"<"):
        if b"<!ENTITY" in head.upper():
            raise FeedError("Feedet indeholder ENTITY-definitioner og afvises af sikkerhedshensyn")
        return "xml"
    return "csv"


def _iter_xml(path: str) -> Iterator[dict]:
    parser_kwargs = dict(
        events=("end",),
        tag=("item", f"{{{ATOM_NS}}}entry", "entry"),
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=True,      # tillader meget lange tekster (beskrivelser), entiteter er slået fra
        recover=False,
    )
    try:
        for _, elem in etree.iterparse(path, **parser_kwargs):
            item: dict = {}
            from_g: set = set()
            for child in elem:
                if not isinstance(child.tag, str):
                    continue
                name = _localname(child.tag)
                if name == "product_detail":
                    detail = {_localname(c.tag): (c.text or "").strip() for c in child
                              if isinstance(c.tag, str)}
                    item.setdefault("product_detail", []).append(detail)
                    continue
                if name == "link" and child.text is None and child.get("href"):
                    value = child.get("href")          # Atom <link href="..."/>
                else:
                    value = (child.text or "").strip()
                is_g = child.tag.startswith(f"{{{G_NS}}}")
                if name in MULTI_FIELDS:
                    item.setdefault(name, []).append(value)
                elif is_g:
                    # g:title vinder over almindelig <title>, hvis begge findes
                    if name not in from_g:
                        item[name] = value
                        from_g.add(name)
                elif name not in item:
                    item[name] = value
            yield item
            # Frigiv hukommelse: ryd elementet og alle tidligere søskende
            elem.clear()
            parent = elem.getparent()
            if parent is not None:
                while elem.getprevious() is not None:
                    del parent[0]
    except etree.XMLSyntaxError as exc:
        raise FeedError(f"Ødelagt XML: {exc}") from exc


def _iter_csv(path: str) -> Iterator[dict]:
    with open(path, "rb") as fb:
        raw_head = fb.read(65536)
    encoding = "utf-8-sig"
    try:
        raw_head.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = "cp1252"
    sample = raw_head.decode(encoding, errors="replace")
    try:
        dialect = csv.Sniffer().sniff(sample.split("\n", 1)[0] + "\n", delimiters="\t;,|")
    except csv.Error:
        dialect = csv.excel_tab if "\t" in sample else csv.excel
    with open(path, "r", encoding=encoding, newline="", errors="replace") as f:
        reader = csv.DictReader(f, dialect=dialect)
        if not reader.fieldnames:
            raise FeedError("CSV-feedet mangler overskrift")
        names = [_localname((n or "").strip().lower().replace("g:", "")) for n in reader.fieldnames]
        try:
            for row in reader:
                item = {}
                for key, (orig, value) in zip(names, row.items()):
                    if key:
                        item[key] = (value or "").strip()
                yield item
        except csv.Error as exc:
            raise FeedError(f"CSV-fejl på linje {reader.line_num}: {exc}") from exc


def iter_feed_items(path: str) -> Iterator[dict]:
    """Giver ét dict pr. vare med Google-feltnavne uden 'g:' (id, title, price, gtin, mpn, ...)."""
    kind = _sniff(path)
    yield from (_iter_xml(path) if kind == "xml" else _iter_csv(path))


# --------------------------------------------------------------------------- hentning

def _assert_public_host(url: str) -> None:
    """Beskytter mod at en shop angiver en URL, der peger ind på vores eget netværk."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise FeedError("Feed-URL skal starte med http:// eller https://")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise FeedError(f"Kan ikke slå {u.hostname} op: {exc}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise FeedError(f"Feed-URL peger på en intern adresse ({ip}) og afvises")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _assert_public_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_feed(url: str, dest_dir: str | None = None) -> str:
    """Henter et feed til en midlertidig fil (pakker gzip ud). Returnerer stien."""
    _assert_public_host(url)
    opener = urllib.request.build_opener(_SafeRedirect)
    req = urllib.request.Request(url, headers={
        "User-Agent": "EuroshopFeedBot/0.1 (+prissammenligning)",
        "Accept-Encoding": "gzip",
    })
    fd, raw_path = tempfile.mkstemp(prefix="feed_", suffix=".raw", dir=dest_dir)
    total = 0
    try:
        with opener.open(req, timeout=FETCH_TIMEOUT) as resp, os.fdopen(fd, "wb") as out:
            if resp.status != 200:
                raise FeedError(f"Serveren svarede {resp.status}")
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FEED_BYTES:
                    raise FeedError("Feedet er større end 2 GB")
                out.write(chunk)
        if total == 0:
            raise FeedError("Serveren sendte et tomt svar")
        with open(raw_path, "rb") as f:
            magic = f.read(2)
        if magic == b"\x1f\x8b":
            out_path = raw_path + ".unz"
            with gzip.open(raw_path, "rb") as src, open(out_path, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            os.remove(raw_path)
            return out_path
        return raw_path
    except Exception:
        if os.path.exists(raw_path):
            os.remove(raw_path)
        raise
