"""SQLite persistence for price observations, verdicts, and metadata."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from .config import ALERT_COOLDOWN_HOURS, DB_PATH, HISTORY_DAYS, Product

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts TEXT NOT NULL,
    product TEXT NOT NULL,
    store TEXT,
    price REAL NOT NULL,
    url TEXT,
    source TEXT,
    is_best INTEGER NOT NULL DEFAULT 0,
    suspect INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_prices_product_ts ON prices(product, run_ts);
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts TEXT NOT NULL,
    product TEXT NOT NULL,
    verdict TEXT NOT NULL,
    confidence INTEGER,
    reason TEXT,
    current_price REAL,
    store TEXT,
    target_price REAL,
    engine TEXT,
    alerted INTEGER NOT NULL DEFAULT 0,
    rules_verdict TEXT
);
CREATE INDEX IF NOT EXISTS idx_verdicts_product_ts ON verdicts(product, run_ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Safely upgrade existing databases with new nullable columns."""
    price_cols = {r["name"] for r in conn.execute("PRAGMA table_info(prices)").fetchall()}
    if "suspect" not in price_cols:
        conn.execute("ALTER TABLE prices ADD COLUMN suspect INTEGER NOT NULL DEFAULT 0")
    verdict_cols = {r["name"] for r in conn.execute("PRAGMA table_info(verdicts)").fetchall()}
    if "rules_verdict" not in verdict_cols:
        conn.execute("ALTER TABLE verdicts ADD COLUMN rules_verdict TEXT")
    conn.commit()


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)  # scheduled runs can overlap
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _ensure_columns(conn)
    return conn


def save_observations(conn, run_ts: str, product: str, observations: list, best, suspect: bool = False) -> None:
    if not observations:
        return
    seen = set()
    rows = []
    for o in observations:
        if not o.price or o.price <= 0:
            continue
        key = (o.store, o.url, o.price)
        if key in seen and o is not best:
            continue
        seen.add(key)
        rows.append((run_ts, product, o.store, o.price, o.url, o.source,
                     1 if o is best else 0, 1 if (suspect and o is best) else 0))
    if not rows:
        return
    conn.executemany(
        "INSERT INTO prices(run_ts, product, store, price, url, source, is_best, suspect) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()


def history_prices(conn, product: str, days: int = HISTORY_DAYS, now: datetime | None = None) -> list[float]:
    since = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT price FROM prices WHERE product=? AND is_best=1 AND suspect=0 AND run_ts>=? ORDER BY run_ts, id",
        (product, since),
    ).fetchall()
    return [r["price"] for r in rows]


def store_history_prices(conn, product: str, store: str, days: int = HISTORY_DAYS,
                         now: datetime | None = None) -> list[float]:
    """Chronological non-suspect prices for a single store."""
    since = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT price FROM prices WHERE product=? AND store=? AND suspect=0 AND run_ts>=? ORDER BY run_ts, id",
        (product, store, since),
    ).fetchall()
    return [r["price"] for r in rows]


def history_rows(conn, product: str, limit: int = 60) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT run_ts, store, price, source FROM prices WHERE product=? AND is_best=1 AND suspect=0 "
        "ORDER BY run_ts DESC, id DESC LIMIT ?",
        (product, limit),
    ).fetchall()


def recent_verdicts(conn, product: str, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT run_ts, verdict, current_price, reason FROM verdicts WHERE product=? ORDER BY id DESC LIMIT ?",
        (product, limit),
    ).fetchall()


def save_verdict(conn, run_ts, product: Product, price, store, verdict: dict, engine: str, alerted: bool,
                 rules_verdict: str | None = None) -> None:
    conn.execute(
        "INSERT INTO verdicts(run_ts, product, verdict, confidence, reason, current_price, store,"
        " target_price, engine, alerted, rules_verdict) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (run_ts, product.name, verdict["verdict"], verdict.get("confidence"), verdict.get("reason"),
         price, store, product.target_price, engine, 1 if alerted else 0, rules_verdict),
    )
    conn.commit()


def last_alert_price(conn, product: str, hours: int = ALERT_COOLDOWN_HOURS, now: datetime | None = None):
    since = ((now or datetime.now()) - timedelta(hours=hours)).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT current_price FROM verdicts WHERE product=? AND alerted=1 AND run_ts>=? ORDER BY id DESC LIMIT 1",
        (product, since),
    ).fetchone()
    return row["current_price"] if row else None


def last_best_price(conn, product: str) -> float | None:
    row = conn.execute(
        "SELECT price FROM prices WHERE product=? AND is_best=1 AND suspect=0 ORDER BY run_ts DESC, id DESC LIMIT 1",
        (product,),
    ).fetchone()
    return row["price"] if row else None


def last_suspect_row(conn, product: str) -> dict | None:
    """Return the latest best-price row dict only if it is currently marked suspect=1."""
    row = conn.execute(
        "SELECT id, price, store, source, suspect FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC, id DESC LIMIT 1",
        (product,),
    ).fetchone()
    if row and row["suspect"]:
        return dict(row)
    return None


def confirm_latest_suspect(conn, product: str) -> float | None:
    """Clear suspect=1 on the latest best-price row for `product`, returning its price or None."""
    row = last_suspect_row(conn, product)
    if not row:
        return None
    conn.execute("UPDATE prices SET suspect=0 WHERE id=?", (row["id"],))
    conn.commit()
    return float(row["price"])


def consecutive_failures(conn, product: str, limit: int = 10) -> int:
    rows = conn.execute(
        "SELECT engine FROM verdicts WHERE product=? ORDER BY id DESC LIMIT ?",
        (product, limit),
    ).fetchall()
    streak = 0
    for r in rows:
        if r["engine"] == "none":
            streak += 1
        else:
            break
    return streak


def store_health_stats(conn, days: int = 7, now: datetime | None = None) -> tuple[list[dict], int]:
    """Return (per-store page/snippet counts, failed-verdict count) for the last `days`."""
    since = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT store, "
        "SUM(CASE WHEN source='page' THEN 1 ELSE 0 END) AS page_cnt, "
        "SUM(CASE WHEN source='snippet' THEN 1 ELSE 0 END) AS snippet_cnt "
        "FROM prices WHERE run_ts>=? GROUP BY store ORDER BY page_cnt DESC, snippet_cnt DESC",
        (since,),
    ).fetchall()
    failed = conn.execute(
        "SELECT COUNT(*) AS cnt FROM verdicts WHERE engine='none' AND run_ts>=?",
        (since,),
    ).fetchone()["cnt"]
    return [dict(r) for r in rows], failed


def meta_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
