"""SQLite 持久层：散字、批次（≤14 页）、用字表、对样页、实收与入账账本。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "data" / "printing.db"


def db_path() -> Path:
    return Path(os.environ.get("PRINTING_DB", str(DEFAULT_DB_PATH)))


def connect(path: Optional[str | Path] = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 一批印件；业务约束每批最多 14 页（在 API / 服务层强制）。
CREATE TABLE IF NOT EXISTS batches (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    note       TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 散字池：按 (字形, 字号) 计数。
CREATE TABLE IF NOT EXISTS loose_type (
    char  TEXT NOT NULL,
    size  INTEGER NOT NULL CHECK (size > 0),
    count INTEGER NOT NULL CHECK (count >= 0),
    PRIMARY KEY (char, size)
);

-- 页：pair_id 自引用对样页（服务层保证双向成对）。
CREATE TABLE IF NOT EXISTS pages (
    id            TEXT PRIMARY KEY,
    batch_id      TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    code          TEXT NOT NULL,
    title         TEXT,
    pair_id       TEXT REFERENCES pages(id),
    position      INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','dispatched','printed','returned')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    dispatched_at TEXT,
    completed_at  TEXT,
    returned_at   TEXT,
    UNIQUE (batch_id, code)
);

CREATE INDEX IF NOT EXISTS idx_pages_batch ON pages(batch_id);
CREATE INDEX IF NOT EXISTS idx_pages_pair ON pages(pair_id);

-- 每页用字表：按字形 + 字号计数。
CREATE TABLE IF NOT EXISTS usage_items (
    page_id TEXT NOT NULL REFERENCES pages(id) ON DELETE CASCADE,
    char    TEXT NOT NULL,
    size    INTEGER NOT NULL CHECK (size > 0),
    count   INTEGER NOT NULL CHECK (count > 0),
    PRIMARY KEY (page_id, char, size)
);

-- 每页第一次报完工登记的实收字数（一页只有一份，重复报不再覆盖）。
CREATE TABLE IF NOT EXISTS page_actuals (
    page_id      TEXT PRIMARY KEY REFERENCES pages(id) ON DELETE CASCADE,
    actual_json  TEXT NOT NULL,
    reported_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    report_count INTEGER NOT NULL DEFAULT 1
);

-- 拆版还字入账记录：page_id 唯一 => 同一页只入账一次。
CREATE TABLE IF NOT EXISTS return_records (
    page_id     TEXT PRIMARY KEY REFERENCES pages(id) ON DELETE CASCADE,
    batch_id    TEXT NOT NULL,
    posted_json TEXT NOT NULL,
    posted_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 完工上报流水（含重复上报标记，便于核对）。
CREATE TABLE IF NOT EXISTS completion_reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   TEXT NOT NULL,
    page_id    TEXT NOT NULL,
    result     TEXT NOT NULL,  -- accepted / duplicate
    reason     TEXT,
    detail     TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 散字变动账本：seed / issue / return / adjust。
CREATE TABLE IF NOT EXISTS loose_ledger (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      TEXT,
    page_id       TEXT,
    change_type   TEXT NOT NULL,
    char          TEXT NOT NULL,
    size          INTEGER NOT NULL,
    delta         INTEGER NOT NULL,
    balance_after INTEGER NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_ledger_batch ON loose_ledger(batch_id);
"""


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_db():
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 散字池基础操作（均在调用方事务内）
# ---------------------------------------------------------------------------

def get_loose_vec(conn: sqlite3.Connection) -> dict[tuple[str, int], int]:
    rows = conn.execute("SELECT char, size, count FROM loose_type").fetchall()
    return {(r["char"], r["size"]): r["count"] for r in rows if r["count"] != 0}


def apply_loose_delta(
    conn: sqlite3.Connection,
    items: list[dict],
    change_type: str,
    batch_id: Optional[str] = None,
    page_id: Optional[str] = None,
) -> None:
    """按 ``[{char,size,delta}]`` 改动散字并记账本。

    delta 为负且库存不足时抛出 ``sqlite3.IntegrityError`` 风格的 ValueError。
    """
    for it in items:
        ch, sz, delta = it["char"], int(it["size"]), int(it["delta"])
        if delta == 0:
            continue
        row = conn.execute(
            "SELECT count FROM loose_type WHERE char=? AND size=?", (ch, sz)
        ).fetchone()
        if row is None:
            new_count = delta
            if new_count < 0:
                raise ValueError(f"散字不足：{ch}({sz}号) 没有库存可扣")
            conn.execute(
                "INSERT INTO loose_type(char,size,count) VALUES(?,?,?)",
                (ch, sz, new_count),
            )
            balance = new_count
        else:
            balance = row["count"] + delta
            if balance < 0:
                raise ValueError(
                    f"散字不足：{ch}({sz}号) 现有 {row['count']}，试图变动 {delta}"
                )
            conn.execute(
                "UPDATE loose_type SET count=? WHERE char=? AND size=?",
                (balance, ch, sz),
            )
        conn.execute(
            """INSERT INTO loose_ledger(batch_id,page_id,change_type,char,size,delta,balance_after)
               VALUES(?,?,?,?,?,?,?)""",
            (batch_id, page_id, change_type, ch, sz, delta, balance),
        )


def set_loose_seed(conn: sqlite3.Connection, items: list[dict], batch_id: str) -> None:
    """初始化散字（仅用于种子 / 重置）：清空后按给定数量入账并记 seed 账本。"""
    conn.execute("DELETE FROM loose_type")
    conn.execute("DELETE FROM loose_ledger")
    for it in items:
        ch, sz, count = it["char"], int(it["size"]), int(it["count"])
        if count <= 0:
            continue
        conn.execute(
            "INSERT INTO loose_type(char,size,count) VALUES(?,?,?)", (ch, sz, count)
        )
        conn.execute(
            """INSERT INTO loose_ledger(batch_id,page_id,change_type,char,size,delta,balance_after)
               VALUES(?,?, 'seed', ?,?,?,?)""",
            (batch_id, None, ch, sz, count, count),
        )
