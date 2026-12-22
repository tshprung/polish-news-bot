"""SQLite: seen article ids + snapshots for cross-run dedup."""
import logging
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from official_sources import read_feed
from retry_queue import retry_articles_and_states, init_retry_queue

from config import (
    DB_PATH,
    FEEDS,
    MAX_ARTICLE_AGE_HOURS,
    RATE_LIMIT_KEY_FUEL_TOURISM_DE_PL,
    RATE_LIMIT_KEY_TK_JUDGE_OATH,
    RATE_LIMIT_KEY_WEATHER,
)

log = logging.getLogger(__name__)

_DEDUP_RECENT_TTL_SEC = 7 * 24 * 3600


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS seen_articles "
        "(id TEXT PRIMARY KEY, sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dedup_recent ("
        "article_id TEXT PRIMARY KEY, title TEXT NOT NULL, summary TEXT NOT NULL, sort_epoch INTEGER NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dedup_recent_epoch ON dedup_recent(sort_epoch)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS weather_post_rate (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), last_sent_epoch INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS channel_rate_limits (rate_key TEXT PRIMARY KEY, last_sent_epoch INTEGER NOT NULL)"
    )
    init_retry_queue(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS digest_translation_attempts (local_date TEXT NOT NULL, article_id TEXT NOT NULL, PRIMARY KEY(local_date, article_id))")
    conn.execute("DELETE FROM digest_translation_attempts WHERE local_date < date('now', '-14 days')")
    _migrate_weather_rate_to_channel_limits(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS telegram_digest_days (local_date TEXT PRIMARY KEY, completed_at TEXT NOT NULL)")
    _init_email_digest_items(conn)
    conn.execute("DELETE FROM seen_articles WHERE sent_at < datetime('now', '-14 days')")
    cutoff = int(time.time()) - _DEDUP_RECENT_TTL_SEC
    conn.execute("DELETE FROM dedup_recent WHERE sort_epoch < ?", (cutoff,))
    conn.commit()
    return conn


def _init_email_digest_items(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS email_digest_items ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, article_id TEXT NOT NULL UNIQUE, url TEXT NOT NULL, "
        "title TEXT NOT NULL, source TEXT NOT NULL, published_at TEXT NULL, published_epoch INTEGER NULL, "
        "created_at TEXT NOT NULL, summary_he TEXT NOT NULL, importance_score INTEGER NOT NULL DEFAULT 0, "
        "category TEXT NULL, region TEXT NULL, email_digest_sent_at TEXT NULL, email_digest_slot TEXT NULL, "
        "telegram_digest_sent_at TEXT NULL, telegram_digest_slot TEXT NULL"
        ")"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_digest_unsent ON email_digest_items(email_digest_sent_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_digest_score ON email_digest_items(importance_score)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_digest_category ON email_digest_items(category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_digest_region ON email_digest_items(region)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_digest_created_at ON email_digest_items(created_at)")

    cols = {r[1] for r in conn.execute("PRAGMA table_info(email_digest_items)").fetchall()}
    added_telegram_columns = False
    for col, ddl in (
        ("published_epoch", "ALTER TABLE email_digest_items ADD COLUMN published_epoch INTEGER NULL"),
        ("telegram_digest_sent_at", "ALTER TABLE email_digest_items ADD COLUMN telegram_digest_sent_at TEXT NULL"),
        ("telegram_digest_slot", "ALTER TABLE email_digest_items ADD COLUMN telegram_digest_slot TEXT NULL"),
    ):
        if col not in cols:
            try:
                conn.execute(ddl)
                if col == "telegram_digest_sent_at":
                    added_telegram_columns = True
            except sqlite3.OperationalError:
                pass
    if "source_text" not in cols:
        conn.execute("ALTER TABLE email_digest_items ADD COLUMN source_text TEXT NOT NULL DEFAULT ''")
    if "rss_summary" not in cols:
        conn.execute("ALTER TABLE email_digest_items ADD COLUMN rss_summary TEXT NOT NULL DEFAULT ''")
    if "telegram_digest_status" not in cols:
        conn.execute("ALTER TABLE email_digest_items ADD COLUMN telegram_digest_status TEXT NOT NULL DEFAULT 'pending'")
    conn.execute("UPDATE email_digest_items SET telegram_digest_status = 'sent' WHERE telegram_digest_sent_at IS NOT NULL")
    # A missed digest should not dump an unbounded backlog into today's brief.
    conn.execute("UPDATE email_digest_items SET telegram_digest_status = 'expired' "
                 "WHERE telegram_digest_status = 'pending' AND (created_at < ? OR published_epoch < ?)",
                 ((datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(), int(time.time()) - 48 * 3600))

    # Existing email-digest history predates the Telegram daily brief. Do not dump
    # the backlog into the first Telegram brief after deployment.
    if added_telegram_columns:
        conn.execute(
            "UPDATE email_digest_items SET telegram_digest_sent_at = COALESCE(created_at, datetime('now')), "
            "telegram_digest_slot = 'pre_telegram_migration' WHERE telegram_digest_sent_at IS NULL"
        )


def _migrate_weather_rate_to_channel_limits(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute("SELECT last_sent_epoch FROM weather_post_rate WHERE singleton = 1").fetchone()
        if row:
            conn.execute(
                "INSERT OR IGNORE INTO channel_rate_limits (rate_key, last_sent_epoch) VALUES (?, ?)",
                (RATE_LIMIT_KEY_WEATHER, row[0]),
            )
    except sqlite3.OperationalError:
        pass


def rate_limit_allowed(conn: sqlite3.Connection, rate_key: str, interval_sec: int) -> bool:
    row = conn.execute("SELECT last_sent_epoch FROM channel_rate_limits WHERE rate_key = ?", (rate_key,)).fetchone()
    return row is None or time.time() - row[0] >= interval_sec


def record_rate_limit_hit(conn: sqlite3.Connection, rate_key: str) -> None:
    conn.execute(
        "INSERT INTO channel_rate_limits (rate_key, last_sent_epoch) VALUES (?, ?) "
        "ON CONFLICT(rate_key) DO UPDATE SET last_sent_epoch = excluded.last_sent_epoch",
        (rate_key, int(time.time())),
    )


def weather_post_allowed(conn: sqlite3.Connection, interval_sec: int) -> bool:
    return rate_limit_allowed(conn, RATE_LIMIT_KEY_WEATHER, interval_sec)


def record_weather_post(conn: sqlite3.Connection) -> None:
    record_rate_limit_hit(conn, RATE_LIMIT_KEY_WEATHER)


def fuel_tourism_post_allowed(conn: sqlite3.Connection, interval_sec: int) -> bool:
    return rate_limit_allowed(conn, RATE_LIMIT_KEY_FUEL_TOURISM_DE_PL, interval_sec)


def record_fuel_tourism_post(conn: sqlite3.Connection) -> None:
    record_rate_limit_hit(conn, RATE_LIMIT_KEY_FUEL_TOURISM_DE_PL)


def tk_judge_oath_post_allowed(conn: sqlite3.Connection, interval_sec: int) -> bool:
    return rate_limit_allowed(conn, RATE_LIMIT_KEY_TK_JUDGE_OATH, interval_sec)


def record_tk_judge_oath_post(conn: sqlite3.Connection) -> None:
    record_rate_limit_hit(conn, RATE_LIMIT_KEY_TK_JUDGE_OATH)


def store_email_digest_item(conn, article: dict, summary_he: str, importance_score: int = 0, category: str | None = None, region: str | None = None) -> bool:
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    published_at = article.get("date")
    published_epoch = None
    try:
        sk = article.get("sort_key")
        if sk is not None:
            published_epoch = int(sk.timestamp())
    except Exception:
        pass
    cur = conn.execute(
        "INSERT OR IGNORE INTO email_digest_items "
        "(article_id, url, title, source, published_at, published_epoch, created_at, summary_he, importance_score, category, region, source_text, rss_summary) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (article.get("id"), article.get("link"), article.get("title"), article.get("source"), published_at,
         published_epoch, now_iso, summary_he, int(importance_score or 0), category, region, article.get("source_text", "")[:8000], (article.get("summary") or "")[:4000]),
    )
    return bool(cur.rowcount)


def _rows_to_digest_items(rows) -> list[dict]:
    return [
        {"id": r[0], "article_id": r[1], "url": r[2], "title": r[3], "source": r[4],
         "published_at": r[5], "published_epoch": r[6], "created_at": r[7], "summary_he": r[8],
         "importance_score": r[9], "category": r[10], "region": r[11], "source_text": r[12] if len(r) > 12 else "", "rss_summary": r[13] if len(r) > 13 else ""}
        for r in rows
    ]


def get_unsent_email_digest_items(conn) -> list[dict]:
    cur = conn.execute(
        "SELECT id, article_id, url, title, source, published_at, published_epoch, created_at, summary_he, importance_score, category, region, source_text, rss_summary "
        "FROM email_digest_items WHERE email_digest_sent_at IS NULL ORDER BY importance_score DESC, id ASC"
    )
    return _rows_to_digest_items(cur.fetchall())


def get_unsent_telegram_digest_items(conn) -> list[dict]:
    cur = conn.execute(
        "SELECT id, article_id, url, title, source, published_at, published_epoch, created_at, summary_he, importance_score, category, region, source_text, rss_summary "
        "FROM email_digest_items WHERE telegram_digest_sent_at IS NULL AND telegram_digest_status = 'pending' ORDER BY importance_score DESC, published_epoch DESC, id DESC"
    )
    return _rows_to_digest_items(cur.fetchall())


def mark_email_digest_items_sent(conn, item_ids: list[int], slot: str, sent_at_iso: str) -> None:
    if not item_ids:
        return
    placeholders = ",".join("?" for _ in item_ids)
    conn.execute(
        f"UPDATE email_digest_items SET email_digest_sent_at = ?, email_digest_slot = ? WHERE id IN ({placeholders}) AND email_digest_sent_at IS NULL",
        (sent_at_iso, slot, *item_ids),
    )


def mark_telegram_digest_items_sent(conn, item_ids: list[int], slot: str, sent_at_iso: str) -> None:
    if not item_ids:
        return
    placeholders = ",".join("?" for _ in item_ids)
    conn.execute(
        f"UPDATE email_digest_items SET telegram_digest_sent_at = ?, telegram_digest_slot = ?, telegram_digest_status = 'sent' WHERE id IN ({placeholders}) AND telegram_digest_sent_at IS NULL",
        (sent_at_iso, slot, *item_ids),
    )


def get_new_articles(conn):
    due, retry_states = retry_articles_and_states(conn)
    new_articles = list(due)
    queued_ids = {item["id"] for item in due}
    now_utc = datetime.now(timezone.utc)
    min_dt = now_utc - timedelta(hours=int(MAX_ARTICLE_AGE_HOURS))
    for feed_url in FEEDS:
        try:
            source, entries = read_feed(feed_url, now_utc)
            for entry in entries:
                article_id = entry.get("id") or entry.get("link")
                if not article_id or article_id in queued_ids:
                    continue
                if article_id in retry_states and retry_states[article_id] != "resolved":
                    # Pending retries respect their backoff even if still in RSS.
                    continue
                exists = conn.execute("SELECT 1 FROM seen_articles WHERE id = ?", (article_id,)).fetchone()
                if exists:
                    continue
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                dt = datetime(*published[:6], tzinfo=timezone.utc) if published else now_utc
                if dt < min_dt:
                    conn.execute("INSERT OR IGNORE INTO seen_articles (id) VALUES (?)", (article_id,))
                    continue
                dt_local = dt.astimezone(ZoneInfo("Europe/Warsaw"))
                queued_ids.add(article_id)
                new_articles.append({
                    "id": article_id,
                    "link": entry.get("link") or article_id,
                    "title": entry.get("title", ""),
                    "summary": re.sub(r"<[^>]+>", "", entry.get("summary", "")),
                    "source": source,
                    "date": entry.get("date_only") or dt_local.strftime("%d.%m.%Y %H:%M"),
                    "sort_key": dt,
                })
        except Exception as e:
            log.error("Failed to fetch %s: %s", feed_url, e)
    conn.commit()
    return new_articles



def get_recent_story_items(conn, days: int = 7, delivered_only: bool = False) -> list[dict]:
    """Shared memory for queued stories, immediate alerts, and delivered digests."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    condition = "julianday(telegram_digest_sent_at) >= julianday(:cutoff)"
    if not delivered_only:
        condition += " OR (telegram_digest_status = 'pending' AND created_at >= :cutoff)"
    rows = conn.execute(
        "SELECT id, title, summary_he, article_id FROM email_digest_items "
        f"WHERE {condition} ORDER BY id DESC LIMIT 2000", {"cutoff": cutoff}
    ).fetchall()
    return [{"id": row[0], "title": row[1], "summary_he": row[2], "article_id": row[3]} for row in rows]


def telegram_digest_day_state(conn, now: datetime) -> tuple[bool, int]:
    """Completion and delivered count for the Warsaw calendar day, excluding alerts."""
    local = now.astimezone(ZoneInfo("Europe/Warsaw"))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    completed = conn.execute("SELECT 1 FROM telegram_digest_days WHERE local_date = ?", (local.date().isoformat(),)).fetchone()
    count = conn.execute(
        "SELECT COUNT(*) FROM email_digest_items WHERE telegram_digest_slot = 'evening' "
        "AND julianday(telegram_digest_sent_at) >= julianday(?) "
        "AND julianday(telegram_digest_sent_at) < julianday(?)", (start.isoformat(), end.isoformat())
    ).fetchone()[0]
    return bool(completed), count


def complete_telegram_digest_day(conn, now: datetime) -> None:
    local = now.astimezone(ZoneInfo("Europe/Warsaw"))
    conn.execute("INSERT OR REPLACE INTO telegram_digest_days (local_date, completed_at) VALUES (?, ?)",
                 (local.date().isoformat(), now.isoformat()))
