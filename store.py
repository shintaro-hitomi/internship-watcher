"""SQLite への永続化。ページのスナップショットと検出済みイベントを保持する。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    key           TEXT PRIMARY KEY,
    company       TEXT NOT NULL,
    url           TEXT NOT NULL,
    content_hash  TEXT,
    text          TEXT,
    etag          TEXT,
    last_modified TEXT,
    fetched_at    TEXT,
    http_status   INTEGER,
    error         TEXT,
    fail_count    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    fingerprint TEXT PRIMARY KEY,
    company     TEXT NOT NULL,
    url         TEXT NOT NULL,
    title       TEXT NOT NULL,
    deadline    TEXT,
    event_date  TEXT,
    snippet     TEXT,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    notified    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_deadline ON events (deadline);

CREATE TABLE IF NOT EXISTS reminders (
    fingerprint TEXT NOT NULL,
    days        INTEGER NOT NULL,
    sent_at     TEXT NOT NULL,
    PRIMARY KEY (fingerprint, days)
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    checked     INTEGER DEFAULT 0,
    changed     INTEGER DEFAULT 0,
    new_events  INTEGER DEFAULT 0,
    errors      INTEGER DEFAULT 0
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


@contextmanager
def connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# snapshots
# --------------------------------------------------------------------------

def get_snapshot(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM snapshots WHERE key = ?", (key,)).fetchone()


def save_snapshot(
    conn: sqlite3.Connection,
    *,
    key: str,
    company: str,
    url: str,
    content_hash: str | None,
    text: str | None,
    etag: str | None,
    last_modified: str | None,
    http_status: int | None,
    error: str | None,
) -> None:
    """成功時は fail_count をリセット、失敗時は本文を保持したままカウントを増やす。"""
    if error:
        conn.execute(
            """
            INSERT INTO snapshots (key, company, url, fetched_at, http_status, error, fail_count)
            VALUES (?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(key) DO UPDATE SET
                fetched_at  = excluded.fetched_at,
                http_status = excluded.http_status,
                error       = excluded.error,
                fail_count  = snapshots.fail_count + 1
            """,
            (key, company, url, now_iso(), http_status, error),
        )
        return

    conn.execute(
        """
        INSERT INTO snapshots
            (key, company, url, content_hash, text, etag, last_modified,
             fetched_at, http_status, error, fail_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
        ON CONFLICT(key) DO UPDATE SET
            content_hash  = excluded.content_hash,
            text          = excluded.text,
            etag          = excluded.etag,
            last_modified = excluded.last_modified,
            fetched_at    = excluded.fetched_at,
            http_status   = excluded.http_status,
            error         = NULL,
            fail_count    = 0
        """,
        (key, company, url, content_hash, text, etag, last_modified, now_iso(), http_status),
    )


def touch_snapshot(conn: sqlite3.Connection, key: str, http_status: int | None) -> None:
    """304 Not Modified など、本文が変わらなかったときの更新。"""
    conn.execute(
        "UPDATE snapshots SET fetched_at = ?, http_status = ?, error = NULL, fail_count = 0 WHERE key = ?",
        (now_iso(), http_status, key),
    )


# --------------------------------------------------------------------------
# events
# --------------------------------------------------------------------------

def upsert_event(
    conn: sqlite3.Connection,
    *,
    fingerprint: str,
    company: str,
    url: str,
    title: str,
    deadline: str | None,
    event_date: str | None,
    snippet: str,
) -> str:
    """戻り値は "new"（初検出）/ "deadline_updated"（締切が判明・変更）/ "same"。"""
    row = conn.execute(
        "SELECT deadline FROM events WHERE fingerprint = ?", (fingerprint,)
    ).fetchone()
    ts = now_iso()

    if row is not None:
        changed = deadline is not None and deadline != row["deadline"]
        conn.execute(
            """UPDATE events SET last_seen = ?,
                   deadline   = COALESCE(?, deadline),
                   event_date = COALESCE(?, event_date)
               WHERE fingerprint = ?""",
            (ts, deadline, event_date, fingerprint),
        )
        if changed:
            # 締切が変わったらリマインド履歴をリセットして再通知できるようにする
            conn.execute("DELETE FROM reminders WHERE fingerprint = ?", (fingerprint,))
            return "deadline_updated"
        return "same"

    conn.execute(
        """INSERT INTO events
               (fingerprint, company, url, title, deadline, event_date, snippet,
                first_seen, last_seen, notified)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
        (fingerprint, company, url, title, deadline, event_date, snippet, ts, ts),
    )
    return "new"


def mark_notified(conn: sqlite3.Connection, fingerprints: list[str]) -> None:
    conn.executemany(
        "UPDATE events SET notified = 1 WHERE fingerprint = ?",
        [(fp,) for fp in fingerprints],
    )


def events_with_deadline_on_or_after(conn: sqlite3.Connection, iso_date: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM events WHERE deadline IS NOT NULL AND deadline >= ? ORDER BY deadline",
        (iso_date,),
    ).fetchall()


def all_events(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM events
           ORDER BY (deadline IS NULL), deadline, company""",
    ).fetchall()


def reminder_already_sent(conn: sqlite3.Connection, fingerprint: str, days: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM reminders WHERE fingerprint = ? AND days = ?", (fingerprint, days)
    ).fetchone()
    return row is not None


def record_reminder(conn: sqlite3.Connection, fingerprint: str, days: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO reminders (fingerprint, days, sent_at) VALUES (?, ?, ?)",
        (fingerprint, days, now_iso()),
    )


# --------------------------------------------------------------------------
# runs
# --------------------------------------------------------------------------

def start_run(conn: sqlite3.Connection) -> int:
    cur = conn.execute("INSERT INTO runs (started_at) VALUES (?)", (now_iso(),))
    conn.commit()
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    checked: int,
    changed: int,
    new_events: int,
    errors: int,
) -> None:
    conn.execute(
        """UPDATE runs SET finished_at = ?, checked = ?, changed = ?,
                           new_events = ?, errors = ? WHERE id = ?""",
        (now_iso(), checked, changed, new_events, errors, run_id),
    )


def is_first_run(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS n FROM snapshots").fetchone()
    return int(row["n"]) == 0
