"""SQLite 连接与表结构。

- 每次请求一个连接（FastAPI 同步路由在线程池中执行，连接不跨线程）。
- 显式 ``BEGIN IMMEDIATE`` 写事务，配合 busy_timeout，保证批量录入与开账
  在并发下也不会出现“检查后被插入”的竞态。
- 账单/明细全部落库为快照，重启后原样可读。
- 自然日口径：车载机可能用 ``YYYY-MM-DD``、``YYYYMMDD``、``YYYY-Www-D``
  三种写法上报同一天，``transactions.day`` / ``bills.day`` 统一存归一化的
  ``YYYY-MM-DD``；原始写法保留在各自的 ``tx_date`` 列。旧库启动时自动补列回填。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import db_path
from .dates import normalize_tx_date

logger = logging.getLogger("clearing")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS transactions (
    serial_no      TEXT PRIMARY KEY,          -- 流水号
    card_no        TEXT NOT NULL,             -- 卡号
    tx_date        TEXT NOT NULL,             -- 上报原始日期写法
    day            TEXT NOT NULL,             -- 自然日归一化 YYYY-MM-DD（清分/开账/按日查询口径）
    minute_of_day  INTEGER NOT NULL CHECK (minute_of_day BETWEEN 0 AND 1439), -- 当天分钟
    operator       TEXT NOT NULL,             -- 运营方
    original_price INTEGER NOT NULL CHECK (original_price > 0),               -- 原价（正整数分）
    ingest_batch   TEXT,
    ingested_at    TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (length(trim(serial_no)) > 0),
    CHECK (length(trim(card_no)) > 0),
    CHECK (length(trim(operator)) > 0)
);

-- 账单（按自然日开账；同一日期可因补传后重开新账而存在多张账单）
CREATE TABLE IF NOT EXISTS bills (
    bill_no           TEXT PRIMARY KEY,       -- 账单号 BYYYYMMDD-NNN
    tx_date           TEXT NOT NULL,          -- 账期日；新账为归一化 YYYY-MM-DD，旧账保留原写法
    day               TEXT NOT NULL,          -- 自然日归一化 YYYY-MM-DD
    seq               INTEGER NOT NULL,       -- 当日第几账（1 起，按自然日连续编号）
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    tx_count          INTEGER NOT NULL,
    group_count       INTEGER NOT NULL,
    total_fare_cents  INTEGER NOT NULL,
    UNIQUE (day, seq)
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
    tx_date            TEXT NOT NULL,        -- 快照：保留开账时流水的日期写法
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


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _backfill_day_column(conn: sqlite3.Connection, table: str) -> None:
    """给旧库补 day 列：按每种历史日期写法归一化后批量回填。"""
    if "day" in _table_columns(conn, table):
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN day TEXT")
    date_rows = conn.execute(
        f"SELECT DISTINCT tx_date FROM {table} WHERE tx_date IS NOT NULL"
    ).fetchall()
    for row in date_rows:
        raw_date = row["tx_date"]
        day = normalize_tx_date(raw_date)  # 旧库数据均经入口校验，此处必合法
        conn.execute(
            f"UPDATE {table} SET day = ? WHERE tx_date = ?", (day, raw_date)
        )
    nulls = conn.execute(
        f"SELECT COUNT(*) AS c FROM {table} WHERE day IS NULL"
    ).fetchone()["c"]
    if nulls:  # 理论不可达，防御性兜底
        raise RuntimeError(f"{table} 迁移后仍有 {nulls} 行缺少归一化日期 day")
    logger.info("旧库迁移：%s 已补 day 列并回填 %s 种日期写法", table, len(date_rows))


def migrate(conn: sqlite3.Connection) -> None:
    """轻量在线迁移：旧版 SQLite 库补归一化日列，数据与旧账快照原样保留。"""
    # 全新库直接得到含 day 的新结构；旧库 IF NOT EXISTS 不动原表，再补列回填。
    # 注意：引用 day 列的索引必须等补列完成后再建，否则旧库 executescript 会失败。
    conn.executescript(SCHEMA)
    _backfill_day_column(conn, "transactions")
    _backfill_day_column(conn, "bills")
    # 新库/旧库统一补齐归一化日索引（旧索引 idx_tx_date_card 保留不删）
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tx_day_card "
        "ON transactions(day, card_no, minute_of_day, serial_no)"
    )


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False：FastAPI/Starlette 把同步依赖与同步端点派发到
    # 线程池，高并发下同一请求的连接创建（get_db 进入）与关闭（get_db 退出）
    # 可能落在不同工作线程；连接仍为每请求独占、绝不跨请求共享，且请求内
    # 顺序使用，故可安全关闭同线程限制。多连接并发由 BEGIN IMMEDIATE +
    # busy_timeout + WAL 串行化保证。
    conn = sqlite3.connect(
        str(path), timeout=15, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        migrate(conn)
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
