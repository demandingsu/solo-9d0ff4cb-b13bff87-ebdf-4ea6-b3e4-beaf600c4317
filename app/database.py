"""SQLite 连接与表结构。

- 每次请求一个连接（FastAPI 同步路由在线程池中执行，连接不跨线程）。
- 显式 ``BEGIN IMMEDIATE`` 写事务，配合 busy_timeout，保证批量录入与开账
  在并发下也不会出现“检查后被插入”的竞态。
- 账单/明细全部落库为快照，重启后原样可读。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import db_path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS transactions (
    serial_no      TEXT PRIMARY KEY,          -- 流水号
    card_no        TEXT NOT NULL,             -- 卡号
    tx_date        TEXT NOT NULL,              -- 日期 YYYY-MM-DD
    minute_of_day  INTEGER NOT NULL CHECK (minute_of_day BETWEEN 0 AND 1439), -- 当天分钟
    operator       TEXT NOT NULL,             -- 运营方
    original_price INTEGER NOT NULL CHECK (original_price > 0),               -- 原价（正整数分）
    ingest_batch   TEXT,
    ingested_at    TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (length(trim(serial_no)) > 0),
    CHECK (length(trim(card_no)) > 0),
    CHECK (length(trim(operator)) > 0)
);
CREATE INDEX IF NOT EXISTS idx_tx_date_card
    ON transactions(tx_date, card_no, minute_of_day, serial_no);

-- 账单（按日期开账；同一日期可因补传后重开新账而存在多张账单）
CREATE TABLE IF NOT EXISTS bills (
    bill_no           TEXT PRIMARY KEY,       -- 账单号 BYYYYMMDD-NNN
    tx_date           TEXT NOT NULL,
    seq               INTEGER NOT NULL,       -- 当日第几账（1 起）
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    tx_count          INTEGER NOT NULL,
    group_count       INTEGER NOT NULL,
    total_fare_cents  INTEGER NOT NULL,
    UNIQUE (tx_date, seq)
);

CREATE TABLE IF NOT EXISTS bill_operators (
    bill_no           TEXT NOT NULL REFERENCES bills(bill_no) ON DELETE CASCADE,
    operator          TEXT NOT NULL,
    receivable_cents  INTEGER NOT NULL CHECK (receivable_cents >= 0),
    tx_count          INTEGER NOT NULL,
    PRIMARY KEY (bill_no, operator)
);

CREATE TABLE IF NOT EXISTS bill_groups (
    bill_no           TEXT NOT NULL REFERENCES bills(bill_no) ON DELETE CASCADE,
    group_seq         INTEGER NOT NULL,       -- 账单内固定组序（1 起）
    card_no           TEXT NOT NULL,
    start_minute      INTEGER NOT NULL,
    end_minute        INTEGER NOT NULL,
    member_count      INTEGER NOT NULL,
    group_fare_cents  INTEGER NOT NULL,
    PRIMARY KEY (bill_no, group_seq)
);

CREATE TABLE IF NOT EXISTS bill_items (
    bill_no            TEXT NOT NULL REFERENCES bills(bill_no) ON DELETE CASCADE,
    seq                INTEGER NOT NULL,     -- 账单内固定平铺顺序（分页顺序）
    group_seq          INTEGER NOT NULL,
    serial_no          TEXT NOT NULL,
    card_no            TEXT NOT NULL,
    tx_date            TEXT NOT NULL,
    minute_of_day      INTEGER NOT NULL,
    operator           TEXT NOT NULL,
    original_price     INTEGER NOT NULL,
    group_fare_cents   INTEGER NOT NULL,
    base_share_cents   INTEGER NOT NULL,     -- 比例向下取整
    bonus_cents        INTEGER NOT NULL,     -- 余分补 1（0/1）
    share_cents        INTEGER NOT NULL,     -- 最终分款
    fraction_rank      INTEGER NOT NULL,     -- 组内小数余数排序名次（1 最大）
    PRIMARY KEY (bill_no, seq),
    UNIQUE (bill_no, serial_no)
);
CREATE INDEX IF NOT EXISTS idx_bill_items_group
    ON bill_items(bill_no, group_seq, seq);
"""


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_db() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式立即写事务；异常回滚，正常提交。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
