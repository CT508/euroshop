"""Database (SQLite i prototypen – skemaet flyttes 1:1 til PostgreSQL senere)."""

import os
import sqlite3

MAX_GTINS_PER_PRODUCT = 3
MAX_MPNS_PER_PRODUCT = 5
UNIT_TYPES = ("ml", "sheets", "m2", "none")

SCHEMA = f"""
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS products (
    id            INTEGER PRIMARY KEY,
    brand         TEXT NOT NULL,
    brand_norm    TEXT NOT NULL,
    title         TEXT NOT NULL,
    category      TEXT,
    unit_type     TEXT NOT NULL DEFAULT 'none'
                  CHECK (unit_type IN ('ml','sheets','m2','none')),
    unit_quantity REAL,
    description   TEXT,
    source_ref    TEXT,                  -- jeres eget varenummer (fra ERP)
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- En EAN kan kun høre til ét masterprodukt (PRIMARY KEY sikrer det)
CREATE TABLE IF NOT EXISTS product_gtins (
    gtin       TEXT PRIMARY KEY,          -- altid GTIN-14
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_gtins_product ON product_gtins(product_id);

-- Fulde producentnumre, f.eks. C13T44J340 og C13T44J34N.
-- Et producentnummer kan kun høre til ét masterprodukt (brand indgår ikke i match).
CREATE TABLE IF NOT EXISTS product_mpns (
    id         INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    mpn_norm   TEXT NOT NULL UNIQUE,
    mpn_raw    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mpns_product ON product_mpns(product_id);

CREATE TABLE IF NOT EXISTS product_images (
    id         INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0
);

-- Databasen håndhæver selv loftet på {MAX_GTINS_PER_PRODUCT} EAN pr. produkt
CREATE TRIGGER IF NOT EXISTS trg_max_gtins
BEFORE INSERT ON product_gtins
WHEN (SELECT COUNT(*) FROM product_gtins WHERE product_id = NEW.product_id) >= {MAX_GTINS_PER_PRODUCT}
BEGIN
    SELECT RAISE(ABORT, 'max {MAX_GTINS_PER_PRODUCT} EAN pr. produkt');
END;

-- ---------------------------------------------------------------- leverandører
CREATE TABLE IF NOT EXISTS shops (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    website       TEXT,
    home_country  TEXT NOT NULL,
    oss           INTEGER NOT NULL DEFAULT 1,   -- opkræver køberlandets moms (OSS)
    b2b           INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS shop_delivery_countries (
    shop_id  INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    country  TEXT NOT NULL,
    PRIMARY KEY (shop_id, country)
);

-- Et feed gælder for ét land: priserne i feedet er forbrugerpriser inkl. det lands moms
CREATE TABLE IF NOT EXISTS shop_feeds (
    id              INTEGER PRIMARY KEY,
    shop_id         INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    url             TEXT,
    country         TEXT NOT NULL,
    active          INTEGER NOT NULL DEFAULT 1,
    last_matched    INTEGER,                    -- antal match ved sidste gode kørsel
    last_success_at TEXT,
    etag            TEXT,                       -- til 'er feedet ændret?'-forespørgsler
    last_modified   TEXT,
    last_file_hash  TEXT                        -- SHA-256 af sidst importerede fil
);


CREATE TABLE IF NOT EXISTS offers (
    id            INTEGER PRIMARY KEY,
    shop_id       INTEGER NOT NULL REFERENCES shops(id) ON DELETE CASCADE,
    feed_id       INTEGER NOT NULL REFERENCES shop_feeds(id) ON DELETE CASCADE,
    product_id    INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    country       TEXT NOT NULL,              -- feedets land
    price_gross   TEXT NOT NULL,              -- som i feedet (inkl. feedlandets moms)
    currency      TEXT NOT NULL,
    vat_rate      TEXT NOT NULL,              -- momssats der blev trukket fra
    price_net     TEXT NOT NULL,              -- ekskl. moms, i feedets valuta
    availability  TEXT NOT NULL DEFAULT 'unknown',
    url           TEXT,
    feed_item_id  TEXT,
    matched_by    TEXT NOT NULL,              -- 'ean' eller 'mpn'
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (shop_id, product_id, country)
);
CREATE INDEX IF NOT EXISTS idx_offers_product ON offers(product_id);
CREATE INDEX IF NOT EXISTS idx_offers_feed ON offers(feed_id);

CREATE TABLE IF NOT EXISTS feed_runs (
    id            INTEGER PRIMARY KEY,
    feed_id       INTEGER NOT NULL REFERENCES shop_feeds(id) ON DELETE CASCADE,
    started_at    TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at   TEXT,
    status        TEXT NOT NULL DEFAULT 'running',   -- ok | unchanged | blocked | failed
    message       TEXT,
    rows_total    INTEGER DEFAULT 0,
    matched       INTEGER DEFAULT 0,
    offers_saved  INTEGER DEFAULT 0,
    offers_removed INTEGER DEFAULT 0,
    reasons_json  TEXT,       -- JSON: årsag -> antal rækker
    unmatched_json TEXT       -- eksempler på umatchede varer (til nye masterprodukter)
);

CREATE TABLE IF NOT EXISTS vat_rates (
    country       TEXT PRIMARY KEY,
    standard_rate TEXT NOT NULL      -- i procent, f.eks. '25' eller '25.5'
);

CREATE TABLE IF NOT EXISTS fx_rates (
    currency  TEXT PRIMARY KEY,
    per_eur   TEXT NOT NULL,         -- 1 EUR = per_eur enheder
    rate_date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS import_runs (
    id          INTEGER PRIMARY KEY,
    filename    TEXT,
    dry_run     INTEGER NOT NULL,
    rows_total  INTEGER NOT NULL DEFAULT 0,
    created     INTEGER NOT NULL DEFAULT 0,
    updated     INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


# Kolonner tilføjet efter første version. Ældre databaser får dem automatisk ved opstart.
MIGRATIONS = [
    ("products", "source_ref", "TEXT"),
    ("shop_feeds", "etag", "TEXT"),
    ("shop_feeds", "last_modified", "TEXT"),
    ("shop_feeds", "last_file_hash", "TEXT"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, coltype in MIGRATIONS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


def default_db_path() -> str:
    return os.environ.get("EUROSHOP_DB", os.path.join(os.getcwd(), "euroshop.db"))


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or default_db_path(), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    from .countries import seed_rates
    seed_rates(conn)
    return conn
