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
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- En EAN kan kun høre til ét masterprodukt (PRIMARY KEY sikrer det)
CREATE TABLE IF NOT EXISTS product_gtins (
    gtin       TEXT PRIMARY KEY,          -- altid GTIN-14
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_gtins_product ON product_gtins(product_id);

-- Fulde producentnumre, f.eks. C13T44J340 og C13T44J34N
CREATE TABLE IF NOT EXISTS product_mpns (
    id         INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    brand_norm TEXT NOT NULL,
    mpn_norm   TEXT NOT NULL,
    mpn_raw    TEXT NOT NULL,
    UNIQUE (brand_norm, mpn_norm)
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


def default_db_path() -> str:
    return os.environ.get("EUROSHOP_DB", os.path.join(os.getcwd(), "euroshop.db"))


def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or default_db_path(), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn
