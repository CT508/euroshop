"""Natkørsel: valutakurser + alle feeds. Køres af et cronjob én gang i døgnet.

    30 2 * * *  cd /srv/euroshop && python3 -m euroshop nightly

Flow:
  1. Dagens ECB-kurser hentes (fejler det, bruges gårsdagens – det logges).
  2. Alle aktive feeds med URL hentes parallelt (maks WORKERS ad gangen, kun én pr. server).
     Serveren spørges "ændret siden sidst?" (ETag/Last-Modified).
  3. Feeds importeres ét ad gangen (databasen skrives kun fra én tråd).
     Er filen uændret, bekræftes de eksisterende tilbud uden ny import.

Tilbud, der ikke er bekræftet i STALE_HOURS (se pricing.py), vises ikke.
"""

import os
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from urllib.parse import urlparse

from .countries import FX_SEED
from .feed_import import FeedReport, import_feed
from .feeds import FeedError, FetchResult, fetch_ecb_rates, fetch_feed, file_sha256

WORKERS = 8


@dataclass
class FeedOutcome:
    feed_id: int
    status: str          # ok | unchanged | blocked | failed
    message: str = ""
    report: FeedReport | None = None


def update_fx_rates(conn) -> str:
    """Opdaterer fx_rates fra ECB. Returnerer en statuslinje."""
    try:
        date, rates = fetch_ecb_rates()
    except FeedError as exc:
        old = conn.execute("SELECT MAX(rate_date) FROM fx_rates").fetchone()[0]
        return f"ADVARSEL: {exc} – bruger kurser fra {old}"
    n = 0
    for cur in FX_SEED:
        if cur == "EUR":
            continue
        if cur in rates:
            conn.execute("UPDATE fx_rates SET per_eur=?, rate_date=? WHERE currency=?",
                         (rates[cur], date, cur))
            n += 1
    return f"ECB-kurser fra {date}: {n} valutaer opdateret"


def _log_failed(conn, feed_id: int, message: str) -> None:
    conn.execute("INSERT INTO feed_runs (feed_id, status, message, finished_at) "
                 "VALUES (?, 'failed', ?, datetime('now'))", (feed_id, message))


def _mark_unchanged(conn, feed_id: int, why: str) -> None:
    """Feedet er uændret: bekræft eksisterende tilbud, så de ikke bliver forældede."""
    conn.execute("UPDATE offers SET updated_at=datetime('now') WHERE feed_id=?", (feed_id,))
    conn.execute("UPDATE shop_feeds SET last_success_at=datetime('now') WHERE id=?", (feed_id,))
    conn.execute("INSERT INTO feed_runs (feed_id, status, message, finished_at, offers_saved) "
                 "VALUES (?, 'unchanged', ?, datetime('now'), "
                 "(SELECT COUNT(*) FROM offers WHERE feed_id=?))", (feed_id, why, feed_id))


def import_file(conn, feed_id: int, path: str, etag=None, last_modified=None) -> FeedOutcome:
    """Importerer en hentet/uploadet fil – springer over, hvis den er identisk med sidst."""
    feed = conn.execute("SELECT * FROM shop_feeds WHERE id=?", (feed_id,)).fetchone()
    digest = file_sha256(path)
    last_ok = conn.execute("SELECT status FROM feed_runs WHERE feed_id=? AND status IN ('ok','unchanged') "
                           "ORDER BY id DESC LIMIT 1", (feed_id,)).fetchone()
    if feed["last_file_hash"] == digest and last_ok:
        _mark_unchanged(conn, feed_id, "Filen er identisk med sidste import")
        conn.execute("UPDATE shop_feeds SET etag=?, last_modified=? WHERE id=?",
                     (etag, last_modified, feed_id))
        return FeedOutcome(feed_id, "unchanged", "identisk fil")
    report = import_feed(conn, feed_id, path)
    if report.status == "ok":
        conn.execute("UPDATE shop_feeds SET last_file_hash=?, etag=?, last_modified=? WHERE id=?",
                     (digest, etag, last_modified, feed_id))
    return FeedOutcome(feed_id, report.status, report.message, report)


def run_feed(conn, feed_id: int, file: str | None = None) -> FeedOutcome:
    """Ét feed: fra fil (upload) eller hent fra URL."""
    feed = conn.execute("SELECT * FROM shop_feeds WHERE id=?", (feed_id,)).fetchone()
    if not feed:
        return FeedOutcome(feed_id, "failed", "feedet findes ikke")
    if file is not None:
        return import_file(conn, feed_id, file)
    if not feed["url"]:
        return FeedOutcome(feed_id, "failed", "feedet har ingen URL")
    try:
        res = fetch_feed(feed["url"], etag=feed["etag"], last_modified=feed["last_modified"])
    except FeedError as exc:
        _log_failed(conn, feed_id, f"Hentning fejlede: {exc}")
        return FeedOutcome(feed_id, "failed", str(exc))
    return _import_fetched(conn, feed_id, res)


def _import_fetched(conn, feed_id: int, res: FetchResult) -> FeedOutcome:
    if res.path is None:
        _mark_unchanged(conn, feed_id, "Serveren svarede 'ikke ændret' (304)")
        return FeedOutcome(feed_id, "unchanged", "304 ikke ændret")
    try:
        return import_file(conn, feed_id, res.path, res.etag, res.last_modified)
    finally:
        if os.path.exists(res.path):
            os.remove(res.path)


def run_all(conn, workers: int = WORKERS, progress=print) -> list[FeedOutcome]:
    feeds = conn.execute(
        """SELECT f.* FROM shop_feeds f JOIN shops s ON s.id = f.shop_id
           WHERE f.active = 1 AND s.active = 1 AND f.url IS NOT NULL ORDER BY f.id""").fetchall()
    host_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)

    def download(feed):
        host = urlparse(feed["url"]).hostname or ""
        with host_locks[host]:                     # kun én hentning ad gangen pr. server
            return fetch_feed(feed["url"], etag=feed["etag"], last_modified=feed["last_modified"])

    outcomes = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(download, f): f for f in feeds}
        for fut in as_completed(futures):           # import sker her i hovedtråden, én ad gangen
            feed = futures[fut]
            try:
                res = fut.result()
            except FeedError as exc:
                _log_failed(conn, feed["id"], f"Hentning fejlede: {exc}")
                outcome = FeedOutcome(feed["id"], "failed", str(exc))
            else:
                outcome = _import_fetched(conn, feed["id"], res)
            outcomes.append(outcome)
            progress(f"feed {outcome.feed_id}: {outcome.status} {outcome.message}".rstrip())
    return outcomes
