"""CSV-import af masterkataloget.

Kolonner (overskrift påkrævet, rækkefølge og store/små bogstaver er ligegyldige):

    brand          påkrævet   Epson
    mpns           påkrævet   C13T44J340|C13T44J34N   (fulde producentnumre, maks 5, adskilt med |)
    eans           valgfri    8715946727745|...        (maks 3, adskilt med |)
    title          påkrævet   Epson T44J3 Vivid Magenta 700 ml
    category       valgfri    Blæk
    unit_type      valgfri    ml | sheets | m2 | none
    unit_quantity  valgfri    700
    description    valgfri    SEO-tekst
    image_urls     valgfri    https://...jpg|https://...jpg

Separator ; , eller tabulator findes automatisk. UTF-8 (også med BOM) og Windows-1252.

Et produkt i CSV'en opdaterer et eksisterende masterprodukt, hvis ét af dets
producentnumre eller EAN allerede findes. Peger identifikatorerne på to
forskellige masterprodukter, afvises rækken. CSV-rækken er facit for produktet:
EAN, producentnumre og billeder erstattes med det, der står i filen.
"""

import csv
import io
import sqlite3
from dataclasses import dataclass, field

from .db import MAX_GTINS_PER_PRODUCT, MAX_MPNS_PER_PRODUCT, UNIT_TYPES
from .normalize import (
    InvalidGTIN,
    display_gtin,
    normalize_brand,
    normalize_gtin,
    normalize_mpn,
    split_multi,
)

COLUMN_ALIASES = {
    "brand": "brand", "mærke": "brand", "producent": "brand",
    "mpns": "mpns", "mpn": "mpns", "sku": "mpns", "varenummer": "mpns",
    "eans": "eans", "ean": "eans", "gtin": "eans", "gtins": "eans",
    "title": "title", "titel": "title", "navn": "title",
    "category": "category", "kategori": "category",
    "unit_type": "unit_type", "enhed": "unit_type",
    "unit_quantity": "unit_quantity", "mængde": "unit_quantity",
    "description": "description", "beskrivelse": "description",
    "image_urls": "image_urls", "billeder": "image_urls", "image_url": "image_urls",
}
REQUIRED = ("brand", "mpns", "title")
TEMPLATE_HEADER = ["brand", "mpns", "eans", "title", "category",
                   "unit_type", "unit_quantity", "description", "image_urls"]
MAX_UPLOAD_BYTES = 50 * 1024 * 1024


@dataclass
class RowError:
    row: int          # linjenummer i filen (overskrift = linje 1)
    message: str


@dataclass
class ImportReport:
    filename: str = ""
    dry_run: bool = False
    rows_total: int = 0
    created: int = 0
    updated: int = 0
    errors: list[RowError] = field(default_factory=list)
    fatal: str | None = None   # fejl der stopper hele importen (f.eks. manglende kolonner)

    @property
    def failed(self) -> int:
        return len({e.row for e in self.errors})


class RowInvalid(Exception):
    pass


def decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _detect_dialect(sample: str):
    try:
        return csv.Sniffer().sniff(sample, delimiters=";,\t")
    except csv.Error:
        class D(csv.excel):
            delimiter = ";"
        return D


def _parse_row(raw: dict) -> dict:
    """Validerer og ensretter én række. Kaster RowInvalid med en forklaring på dansk."""
    problems = []
    brand = (raw.get("brand") or "").strip()
    title = (raw.get("title") or "").strip()
    if not brand:
        problems.append("brand mangler")
    if not title:
        problems.append("title mangler")

    mpns_raw = split_multi(raw.get("mpns"))
    if not mpns_raw:
        problems.append("mindst ét producentnummer (mpns) er påkrævet")
    if len(mpns_raw) > MAX_MPNS_PER_PRODUCT:
        problems.append(f"{len(mpns_raw)} producentnumre – maks {MAX_MPNS_PER_PRODUCT}")
    mpns = {}
    for m in mpns_raw:
        n = normalize_mpn(m)
        if n:
            mpns.setdefault(n, m.strip())

    eans_raw = split_multi(raw.get("eans"))
    if len(eans_raw) > MAX_GTINS_PER_PRODUCT:
        problems.append(f"{len(eans_raw)} EAN – maks {MAX_GTINS_PER_PRODUCT}")
    gtins = []
    for e in eans_raw:
        try:
            g = normalize_gtin(e)
            if g not in gtins:
                gtins.append(g)
        except InvalidGTIN as exc:
            problems.append(f"ugyldig EAN: {exc}")

    unit_type = (raw.get("unit_type") or "none").strip().lower() or "none"
    if unit_type not in UNIT_TYPES:
        problems.append(f"unit_type '{unit_type}' skal være én af {', '.join(UNIT_TYPES)}")
    qty_raw = (raw.get("unit_quantity") or "").strip().replace(",", ".")
    unit_quantity = None
    if qty_raw:
        try:
            unit_quantity = float(qty_raw)
            if unit_quantity <= 0:
                raise ValueError
        except ValueError:
            problems.append(f"unit_quantity '{raw.get('unit_quantity')}' er ikke et positivt tal")
    if unit_type != "none" and unit_quantity is None:
        problems.append(f"unit_quantity mangler for unit_type '{unit_type}'")

    images = split_multi(raw.get("image_urls"))
    for url in images:
        if not url.lower().startswith(("https://", "http://")):
            problems.append(f"billed-URL skal starte med https:// – fik '{url}'")

    if problems:
        raise RowInvalid("; ".join(problems))

    return {
        "brand": brand,
        "brand_norm": normalize_brand(brand),
        "title": title,
        "category": (raw.get("category") or "").strip() or None,
        "unit_type": unit_type,
        "unit_quantity": unit_quantity,
        "description": (raw.get("description") or "").strip() or None,
        "mpns": mpns,          # {norm: raw}
        "gtins": gtins,        # [gtin14]
        "images": images,
    }


def _find_existing(conn: sqlite3.Connection, item: dict) -> set[int]:
    ids = set()
    for g in item["gtins"]:
        r = conn.execute("SELECT product_id FROM product_gtins WHERE gtin = ?", (g,)).fetchone()
        if r:
            ids.add(r[0])
    for m in item["mpns"]:
        r = conn.execute(
            "SELECT product_id FROM product_mpns WHERE brand_norm = ? AND mpn_norm = ?",
            (item["brand_norm"], m),
        ).fetchone()
        if r:
            ids.add(r[0])
    return ids


def _write_product(conn: sqlite3.Connection, item: dict, product_id: int | None) -> int:
    fields = (item["brand"], item["brand_norm"], item["title"], item["category"],
              item["unit_type"], item["unit_quantity"], item["description"])
    if product_id is None:
        cur = conn.execute(
            """INSERT INTO products (brand, brand_norm, title, category, unit_type,
                                     unit_quantity, description)
               VALUES (?,?,?,?,?,?,?)""", fields)
        product_id = cur.lastrowid
    else:
        conn.execute(
            """UPDATE products SET brand=?, brand_norm=?, title=?, category=?, unit_type=?,
                   unit_quantity=?, description=?, updated_at=datetime('now')
               WHERE id=?""", fields + (product_id,))
        for table in ("product_gtins", "product_mpns", "product_images"):
            conn.execute(f"DELETE FROM {table} WHERE product_id = ?", (product_id,))

    conn.executemany("INSERT INTO product_gtins (gtin, product_id) VALUES (?, ?)",
                     [(g, product_id) for g in item["gtins"]])
    conn.executemany(
        "INSERT INTO product_mpns (product_id, brand_norm, mpn_norm, mpn_raw) VALUES (?,?,?,?)",
        [(product_id, item["brand_norm"], n, r) for n, r in item["mpns"].items()])
    conn.executemany(
        "INSERT INTO product_images (product_id, url, position) VALUES (?,?,?)",
        [(product_id, u, i) for i, u in enumerate(item["images"])])
    return product_id


def import_master_csv(conn: sqlite3.Connection, data: bytes, filename: str = "",
                      dry_run: bool = False) -> ImportReport:
    """Importerer masterkatalog fra CSV-bytes. dry_run=True gemmer intet."""
    report = ImportReport(filename=filename, dry_run=dry_run)
    if len(data) > MAX_UPLOAD_BYTES:
        report.fatal = f"Filen er for stor (maks {MAX_UPLOAD_BYTES // 1024 // 1024} MB)"
        return report

    text = decode_bytes(data)
    reader = csv.DictReader(io.StringIO(text, newline=""), dialect=_detect_dialect(text[:5000]))
    if not reader.fieldnames:
        report.fatal = "Filen er tom eller mangler en overskriftslinje"
        return report

    mapping = {}
    for col in reader.fieldnames:
        key = COLUMN_ALIASES.get((col or "").strip().lower())
        if key:
            mapping[col] = key
    missing = [c for c in REQUIRED if c not in mapping.values()]
    if missing:
        report.fatal = ("Manglende kolonner: " + ", ".join(missing)
                        + ". Fundne kolonner: " + ", ".join(reader.fieldnames))
        return report

    # Hvilken række i filen har allerede brugt en given identifikator?
    seen_gtin: dict[str, int] = {}
    seen_mpn: dict[tuple, int] = {}
    touched_products: dict[int, int] = {}

    conn.execute("BEGIN")
    try:
        for raw_row in reader:
            line = reader.line_num
            row = {mapping[k]: v for k, v in raw_row.items() if k in mapping}
            if not any((v or "").strip() for v in row.values()):
                continue  # tom linje
            report.rows_total += 1
            try:
                item = _parse_row(row)

                dup = []
                for g in item["gtins"]:
                    if g in seen_gtin:
                        dup.append(f"EAN {display_gtin(g)} står også på linje {seen_gtin[g]}")
                for m in item["mpns"]:
                    k = (item["brand_norm"], m)
                    if k in seen_mpn:
                        dup.append(f"producentnummer {item['mpns'][m]} står også på linje {seen_mpn[k]}")
                if dup:
                    raise RowInvalid("; ".join(dup))

                existing = _find_existing(conn, item)
                if len(existing) > 1:
                    raise RowInvalid(
                        "EAN/producentnumre tilhører flere forskellige masterprodukter "
                        f"(id {', '.join(map(str, sorted(existing)))}) – ret dem manuelt")
                product_id = next(iter(existing), None)
                if product_id is not None and product_id in touched_products:
                    raise RowInvalid(
                        f"samme masterprodukt (id {product_id}) blev allerede opdateret "
                        f"på linje {touched_products[product_id]}")

                conn.execute("SAVEPOINT row")
                try:
                    pid = _write_product(conn, item, product_id)
                    conn.execute("RELEASE row")
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK TO row")
                    conn.execute("RELEASE row")
                    raise RowInvalid(f"databasefejl: {exc}")

                touched_products[pid] = line
                for g in item["gtins"]:
                    seen_gtin[g] = line
                for m in item["mpns"]:
                    seen_mpn[(item["brand_norm"], m)] = line
                if product_id is None:
                    report.created += 1
                else:
                    report.updated += 1
            except RowInvalid as exc:
                report.errors.append(RowError(line, str(exc)))
    except csv.Error as exc:
        conn.execute("ROLLBACK")
        report.fatal = f"CSV-filen kunne ikke læses (linje {reader.line_num}): {exc}"
        return report
    except Exception:
        conn.execute("ROLLBACK")
        raise

    if dry_run:
        conn.execute("ROLLBACK")
    else:
        conn.execute(
            """INSERT INTO import_runs (filename, dry_run, rows_total, created, updated, failed)
               VALUES (?,?,?,?,?,?)""",
            (filename, 0, report.rows_total, report.created, report.updated, report.failed))
        conn.execute("COMMIT")
    return report


def template_csv() -> str:
    out = io.StringIO()
    w = csv.writer(out, delimiter=";")
    w.writerow(TEMPLATE_HEADER)
    w.writerow(["Epson", "C13T44J340|C13T44J34N", "8715946727745",
                "Epson T44J3 Vivid Magenta 700 ml", "Blæk", "ml", "700",
                "Original Epson UltraChrome PRO12-patron.", ""])
    return out.getvalue()
