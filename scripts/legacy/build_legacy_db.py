#!/usr/bin/env python3
"""生成“修复前”版本的旧 SQLite 库（仅标准库），用于迁移/续号/旧账实测。

旧库特征（与本仓库修复前的 schema 完全一致）：
- transactions / bills 表没有 day 列，索引基于原始 tx_date 字符串；
- 同一天 2026-12-03 的流水以三种写法落库（2026-12-03 / 20261203 / 2026-W49-4）；
- 已存在一张用紧凑写法开的旧账 B20261203-001，只冻结了其中 2 笔（漏算）。

用法：
  python3 -I scripts/legacy/build_legacy_db.py /tmp/legacy-demo/legacy.db
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

LEGACY_SCHEMA = """
CREATE TABLE transactions (
    serial_no TEXT PRIMARY KEY,
    card_no TEXT NOT NULL,
    tx_date TEXT NOT NULL,
    minute_of_day INTEGER NOT NULL,
    operator TEXT NOT NULL,
    original_price INTEGER NOT NULL,
    ingest_batch TEXT,
    ingested_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_tx_date_card
    ON transactions(tx_date, card_no, minute_of_day, serial_no);
CREATE TABLE bills (
    bill_no TEXT PRIMARY KEY,
    tx_date TEXT NOT NULL,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    tx_count INTEGER NOT NULL,
    group_count INTEGER NOT NULL,
    total_fare_cents INTEGER NOT NULL,
    UNIQUE (tx_date, seq)
);
CREATE TABLE bill_operators (
    bill_no TEXT NOT NULL,
    operator TEXT NOT NULL,
    receivable_cents INTEGER NOT NULL,
    tx_count INTEGER NOT NULL,
    PRIMARY KEY (bill_no, operator)
);
CREATE TABLE bill_groups (
    bill_no TEXT NOT NULL,
    group_seq INTEGER NOT NULL,
    card_no TEXT NOT NULL,
    start_minute INTEGER NOT NULL,
    end_minute INTEGER NOT NULL,
    member_count INTEGER NOT NULL,
    group_fare_cents INTEGER NOT NULL,
    PRIMARY KEY (bill_no, group_seq)
);
CREATE TABLE bill_items (
    bill_no TEXT NOT NULL,
    seq INTEGER NOT NULL,
    group_seq INTEGER NOT NULL,
    serial_no TEXT NOT NULL,
    card_no TEXT NOT NULL,
    tx_date TEXT NOT NULL,
    minute_of_day INTEGER NOT NULL,
    operator TEXT NOT NULL,
    original_price INTEGER NOT NULL,
    group_fare_cents INTEGER NOT NULL,
    base_share_cents INTEGER NOT NULL,
    bonus_cents INTEGER NOT NULL,
    share_cents INTEGER NOT NULL,
    fraction_rank INTEGER NOT NULL,
    PRIMARY KEY (bill_no, seq),
    UNIQUE (bill_no, serial_no)
);
"""

LEGACY_TX = [
    # 旧账只冻结了前两笔（紧凑写法），后两笔在修复前会被漏算
    ("L-001", "C001", "20261203", 600, "一公司", 200),
    ("L-002", "C001", "20261203", 659, "二公司", 100),
    ("L-003", "C001", "2026-12-03", 540, "三公司", 500),
    ("L-004", "C002", "2026-W49-4", 480, "一公司", 300),
    ("L-005", "C002", "2026-W49-4", 500, "二公司", 300),
]

LEGACY_BILL_NO = "B20261203-001"
LEGACY_BILL_ITEMS = [
    (LEGACY_BILL_NO, 1, 1, "L-001", "C001", "20261203", 600, "一公司",
     200, 200, 133, 0, 133, 2),
    (LEGACY_BILL_NO, 2, 1, "L-002", "C001", "20261203", 659, "二公司",
     100, 200, 66, 1, 67, 1),
]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    target = Path(sys.argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()

    conn = sqlite3.connect(str(target))
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO transactions (serial_no, card_no, tx_date, minute_of_day,"
            " operator, original_price) VALUES (?, ?, ?, ?, ?, ?)",
            LEGACY_TX,
        )
        conn.execute(
            "INSERT INTO bills (bill_no, tx_date, seq, tx_count, group_count,"
            " total_fare_cents) VALUES (?, ?, ?, ?, ?, ?)",
            (LEGACY_BILL_NO, "20261203", 1, 2, 1, 200),
        )
        conn.execute(
            "INSERT INTO bill_operators VALUES (?, ?, ?, ?)",
            (LEGACY_BILL_NO, "一公司", 133, 1),
        )
        conn.execute(
            "INSERT INTO bill_operators VALUES (?, ?, ?, ?)",
            (LEGACY_BILL_NO, "二公司", 67, 1),
        )
        conn.execute(
            "INSERT INTO bill_groups VALUES (?, ?, ?, ?, ?, ?, ?)",
            (LEGACY_BILL_NO, 1, "C001", 600, 659, 2, 200),
        )
        conn.executemany(
            "INSERT INTO bill_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            LEGACY_BILL_ITEMS,
        )
        conn.commit()
    finally:
        conn.close()

    cols = [r[1] for r in sqlite3.connect(str(target)).execute("PRAGMA table_info(transactions)")]
    assert "day" not in cols, "旧库不应包含 day 列"
    print(f"旧库已生成：{target}（transactions {len(LEGACY_TX)} 行，"
          f"旧账 {LEGACY_BILL_NO} 2 行明细，无 day 列）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
