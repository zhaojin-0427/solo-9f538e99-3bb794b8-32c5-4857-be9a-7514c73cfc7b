"""SQLite 存取层：会话、排程步骤、事件流水。"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

DEFAULT_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "instance", "clock.db"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    initial_hand  INTEGER NOT NULL,
    initial_next  INTEGER NOT NULL,
    target        INTEGER NOT NULL,
    limit_rounds  INTEGER NOT NULL,
    strategy      TEXT    NOT NULL,
    hand          INTEGER NOT NULL,
    next_strike   INTEGER NOT NULL,
    used_rounds   INTEGER NOT NULL DEFAULT 0,
    revision      INTEGER NOT NULL DEFAULT 1,
    status        TEXT NOT NULL DEFAULT 'active',
    stop_reason   TEXT    NOT NULL DEFAULT '',
    needs_replan  INTEGER NOT NULL DEFAULT 0,
    replan_prefix TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS steps (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    revision       INTEGER NOT NULL,
    seq            INTEGER NOT NULL,
    action         TEXT    NOT NULL,
    hours          INTEGER NOT NULL,
    planned_strikes INTEGER NOT NULL,
    from_hand      INTEGER NOT NULL,
    from_next      INTEGER NOT NULL,
    to_hand        INTEGER NOT NULL,
    to_next        INTEGER NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'pending',
    actual_hand    INTEGER,
    actual_next    INTEGER,
    actual_strikes INTEGER,
    mismatched     INTEGER NOT NULL DEFAULT 0,
    confirmed_at   TEXT,
    UNIQUE (session_id, revision, seq)
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    created_at TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    message    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_steps_session
    ON steps(session_id, revision, seq);
CREATE INDEX IF NOT EXISTS idx_events_session
    ON events(session_id, id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path() -> str:
    return os.environ.get("CLOCK_DB", DEFAULT_DB)


def connect(path: str | None = None) -> sqlite3.Connection:
    target = path or db_path()
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    # 建表语句在隐式事务外执行，避免与 BEGIN IMMEDIATE 写入事务冲突。
    conn.executescript(SCHEMA)
    _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """对旧库做轻量补列，保证重启升级后老调校单仍能继续续排。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "needs_replan" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN needs_replan INTEGER NOT NULL DEFAULT 0"
        )
    if "replan_prefix" not in columns:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN replan_prefix TEXT NOT NULL DEFAULT ''"
        )


def transaction(conn: sqlite3.Connection):
    """串行化写入事务：立刻取写锁，避免多进程竞态导致重复扣轮。

    用法：``with transaction(conn): ...``；异常时整体回滚。
    """
    from contextlib import contextmanager

    @contextmanager
    def _tx():
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    return _tx()


def ensure_db(path: str | None = None) -> None:
    conn = connect(path)
    try:
        init_db(conn)
    finally:
        conn.close()
