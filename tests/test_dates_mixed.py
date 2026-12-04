"""多日期写法修复的测试。

覆盖：
- 日期归一化纯函数（三种写法等价、非法日期拒绝）；
- 混有三种写法的同日流水：按日查全、一次开账全量分组、
  不同写法重复开账不再 500 且账序连续、新账账期为 YYYY-MM-DD；
- 旧库（无 day 列、旧账单）启动迁移后：旧账凭原号汇总/明细分页原样、
  新账从该自然日历史最大账序续号；
- 并发开账：多线程各拿一个账序号，无 500、无重号。
"""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.dates import normalize_tx_date
from app.main import app


def batch_payload(rows):
    return {"transactions": rows}


def row(serial, minute, price, card="C1", operator="O1", date="2026-12-03"):
    return {
        "serial_no": serial,
        "card_no": card,
        "tx_date": date,
        "minute_of_day": minute,
        "operator": operator,
        "original_price": price,
    }


class NormalizeDateTests(unittest.TestCase):
    def test_three_spellings_same_day(self):
        for spelling in ("2026-12-03", "20261203", "2026-W49-4"):
            self.assertEqual(normalize_tx_date(spelling), "2026-12-03")

    def test_normalized_is_iso_calendar_date(self):
        self.assertEqual(normalize_tx_date("20260101"), "2026-01-01")
        # ISO 周日历：2026-W01-1 = 2025-12-29（周一）；2026-W49-4 = 2026-12-03（周四）
        self.assertEqual(normalize_tx_date("2026-W01-1"), "2025-12-29")
        self.assertEqual(normalize_tx_date("2026-W49-4"), "2026-12-03")
        self.assertEqual(normalize_tx_date("2027-W01-1"), "2027-01-04")

    def test_whitespace_tolerated(self):
        self.assertEqual(normalize_tx_date("  20261203 "), "2026-12-03")

    def test_invalid_dates_rejected(self):
        for bad in ("2026-13-40", "20261303", "2026-W54-1", "2026-W49-8",
                    "not-a-date", "2026-12", ""):
            with self.assertRaises(ValueError, msg=bad):
                normalize_tx_date(bad)


class MixedSpellingsApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self._tmp.name) / "mixed.db"
        os.environ["CLEARING_DB_PATH"] = str(self.db_file)

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("CLEARING_DB_PATH", None)

    def client(self):
        return TestClient(app, raise_server_exceptions=True)

    def test_ingest_keeps_raw_spelling_but_groups_by_natural_day(self):
        with self.client() as c:
            r = c.post("/api/transactions/batch", json=batch_payload([
                row("T1", 600, 200, date="2026-12-03"),
                row("T2", 610, 100, date="20261203"),
                row("T3", 620, 100, date="2026-W49-4"),
            ]))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["inserted"], 3)

            # 三种写法按日查询都查全 3 笔，且原始写法保留、day 已归一
            for spelling in ("2026-12-03", "20261203", "2026-W49-4"):
                r = c.get("/api/transactions",
                          params={"tx_date": spelling, "page_size": 100})
                self.assertEqual(r.status_code, 200)
                body = r.json()
                self.assertEqual(body["total"], 3)
                self.assertEqual({it["serial_no"] for it in body["items"]},
                                 {"T1", "T2", "T3"})
                self.assertTrue(all(it["day"] == "2026-12-03" for it in body["items"]))
            raw = {it["serial_no"]: it["tx_date"]
                   for it in c.get("/api/transactions",
                                   params={"tx_date": "2026-12-03",
                                           "page_size": 100}).json()["items"]}
            self.assertEqual(raw, {"T1": "2026-12-03", "T2": "20261203",
                                   "T3": "2026-W49-4"})

            # 任一写法开账都是同一张自然日账，3 笔一起清分（同卡 60 分钟内 1 组）
            for spelling in ("2026-12-03", "20261203", "2026-W49-4"):
                r = c.post("/api/bills", json={"tx_date": spelling})
                self.assertEqual(r.status_code, 201, r.text)
                bill = r.json()
                self.assertEqual(bill["tx_date"], "2026-12-03")
                self.assertEqual(bill["tx_count"], 3)
                self.assertEqual(bill["group_count"], 1)
                self.assertEqual(bill["total_fare_cents"], 200)

            # 三种写法各开一次 -> 三张账，序号 1/2/3 连续，账单号不撞、无 500
            bills = c.get("/api/bills", params={"tx_date": "20261203"}).json()
            self.assertEqual([b["bill_no"] for b in bills],
                             ["B20261203-001", "B20261203-002", "B20261203-003"])
            self.assertTrue(all(b["tx_date"] == "2026-12-03" for b in bills))

            # 新账明细：快照里的日期统一为归一化 YYYY-MM-DD
            items = c.get("/api/bills/B20261203-003/items",
                          params={"page_size": 100}).json()["items"]
            self.assertEqual({it["serial_no"] for it in items}, {"T1", "T2", "T3"})
            self.assertTrue(all(it["tx_date"] == "2026-12-03" for it in items))

    def test_invalid_date_spelling_is_rejected_not_500(self):
        with self.client() as c:
            r = c.post("/api/transactions/batch",
                       json=batch_payload([row("X1", 600, 100, date="2026-13-99")]))
            self.assertEqual(r.status_code, 422)
            r = c.post("/api/bills", json={"tx_date": "2026-W54-1"})
            self.assertEqual(r.status_code, 422)
            # 查询参数非法 -> 400（ValueError 统一处理），不是 500
            r = c.get("/api/transactions", params={"tx_date": "nonsense"})
            self.assertEqual(r.status_code, 400)
            r = c.get("/api/bills", params={"tx_date": "nonsense"})
            self.assertEqual(r.status_code, 400)


class LegacyDbMigrationTests(unittest.TestCase):
    """模拟修复前的旧库：transactions/bills 无 day 列，日期混写法，且已有旧账。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self._tmp.name) / "legacy.db"
        os.environ["CLEARING_DB_PATH"] = str(self.db_file)
        self._build_legacy_db()

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("CLEARING_DB_PATH", None)

    def _build_legacy_db(self):
        conn = sqlite3.connect(str(self.db_file))
        try:
            conn.executescript(
                """
                CREATE TABLE transactions (
                    serial_no TEXT PRIMARY KEY, card_no TEXT NOT NULL,
                    tx_date TEXT NOT NULL, minute_of_day INTEGER NOT NULL,
                    operator TEXT NOT NULL, original_price INTEGER NOT NULL,
                    ingest_batch TEXT,
                    ingested_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX idx_tx_date_card
                    ON transactions(tx_date, card_no, minute_of_day, serial_no);
                CREATE TABLE bills (
                    bill_no TEXT PRIMARY KEY, tx_date TEXT NOT NULL,
                    seq INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    tx_count INTEGER NOT NULL, group_count INTEGER NOT NULL,
                    total_fare_cents INTEGER NOT NULL, UNIQUE (tx_date, seq)
                );
                CREATE TABLE bill_operators (
                    bill_no TEXT NOT NULL, operator TEXT NOT NULL,
                    receivable_cents INTEGER NOT NULL, tx_count INTEGER NOT NULL,
                    PRIMARY KEY (bill_no, operator)
                );
                CREATE TABLE bill_groups (
                    bill_no TEXT NOT NULL, group_seq INTEGER NOT NULL, card_no TEXT NOT NULL,
                    start_minute INTEGER NOT NULL, end_minute INTEGER NOT NULL,
                    member_count INTEGER NOT NULL, group_fare_cents INTEGER NOT NULL,
                    PRIMARY KEY (bill_no, group_seq)
                );
                CREATE TABLE bill_items (
                    bill_no TEXT NOT NULL, seq INTEGER NOT NULL, group_seq INTEGER NOT NULL,
                    serial_no TEXT NOT NULL, card_no TEXT NOT NULL, tx_date TEXT NOT NULL,
                    minute_of_day INTEGER NOT NULL, operator TEXT NOT NULL,
                    original_price INTEGER NOT NULL, group_fare_cents INTEGER NOT NULL,
                    base_share_cents INTEGER NOT NULL, bonus_cents INTEGER NOT NULL,
                    share_cents INTEGER NOT NULL, fraction_rank INTEGER NOT NULL,
                    PRIMARY KEY (bill_no, seq), UNIQUE (bill_no, serial_no)
                );
                """
            )
            # 旧流水：两种写法各 2 笔，旧账只冻结了紧凑写法那 2 笔（漏算另外 2 笔）
            conn.executemany(
                "INSERT INTO transactions (serial_no, card_no, tx_date, minute_of_day,"
                " operator, original_price) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("L1", "C1", "20261203", 600, "一公司", 200),
                    ("L2", "C1", "20261203", 659, "二公司", 100),
                    ("L3", "C1", "2026-12-03", 480, "一公司", 300),
                    ("L4", "C2", "2026-W49-4", 500, "二公司", 300),
                ],
            )
            # 旧账（修复前用紧凑日期开的，账期列原样保留紧凑写法）
            conn.execute(
                "INSERT INTO bills (bill_no, tx_date, seq, tx_count, group_count,"
                " total_fare_cents) VALUES (?, ?, ?, ?, ?, ?)",
                ("B20261203-001", "20261203", 1, 2, 1, 200),
            )
            conn.execute(
                "INSERT INTO bill_operators VALUES (?, ?, ?, ?)",
                ("B20261203-001", "一公司", 133, 1),
            )
            conn.execute(
                "INSERT INTO bill_operators VALUES (?, ?, ?, ?)",
                ("B20261203-001", "二公司", 67, 1),
            )
            conn.execute(
                "INSERT INTO bill_groups VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("B20261203-001", 1, "C1", 600, 659, 2, 200),
            )
            conn.executemany(
                "INSERT INTO bill_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("B20261203-001", 1, 1, "L1", "C1", "20261203", 600, "一公司",
                     200, 200, 133, 0, 133, 2),
                    ("B20261203-001", 2, 1, "L2", "C1", "20261203", 659, "二公司",
                     100, 200, 66, 1, 67, 1),
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def test_migration_backfills_day_and_preserves_legacy_bill(self):
        with TestClient(app) as c:
            # 启动即迁移；按日查流水三种写法都查全 4 笔
            for spelling in ("2026-12-03", "20261203", "2026-W49-4"):
                body = c.get("/api/transactions",
                             params={"tx_date": spelling, "page_size": 100}).json()
                self.assertEqual(body["total"], 4, spelling)

            # 旧账凭原号：汇总与各页明细保持原样（账期列仍是旧写法）
            summary = c.get("/api/bills/B20261203-001")
            self.assertEqual(summary.status_code, 200)
            self.assertEqual(summary.json()["tx_date"], "20261203")
            self.assertEqual(summary.json()["tx_count"], 2)
            self.assertEqual(
                {o["operator"]: o["receivable_cents"]
                 for o in summary.json()["operator_totals"]},
                {"一公司": 133, "二公司": 67},
            )
            page1 = c.get("/api/bills/B20261203-001/items",
                          params={"page": 1, "page_size": 1}).json()
            page2 = c.get("/api/bills/B20261203-001/items",
                          params={"page": 2, "page_size": 1}).json()
            self.assertEqual([it["serial_no"] for it in page1["items"]], ["L1"])
            self.assertEqual([it["serial_no"] for it in page2["items"]], ["L2"])
            self.assertEqual(page2["items"][0]["tx_date"], "20261203")
            self.assertEqual(page2["items"][0]["share_cents"], 67)

            # 新账从该自然日历史最大账序（001）续编 -> 002，且纳入全部 4 笔
            r = c.post("/api/bills", json={"tx_date": "2026-W49-4"})
            self.assertEqual(r.status_code, 201, r.text)
            new_bill = r.json()
            self.assertEqual(new_bill["bill_no"], "B20261203-002")
            self.assertEqual(new_bill["tx_date"], "2026-12-03")
            self.assertEqual(new_bill["tx_count"], 4)

            # 账单列表按自然日查全（旧账 + 新账），顺序按账序
            bills = c.get("/api/bills", params={"tx_date": "2026-12-03"}).json()
            self.assertEqual([b["bill_no"] for b in bills],
                             ["B20261203-001", "B20261203-002"])

            # 旧账在新账开完后仍原样
            again = c.get("/api/bills/B20261203-001/items",
                          params={"page_size": 100}).json()
            self.assertEqual(
                [it["serial_no"] for it in again["items"]], ["L1", "L2"])
            self.assertEqual(
                sum(it["share_cents"] for it in again["items"]), 200)

    def test_migration_idempotent_across_restarts(self):
        with TestClient(app):
            pass
        with TestClient(app) as c:
            body = c.get("/api/transactions",
                         params={"tx_date": "20261203", "page_size": 100}).json()
            self.assertEqual(body["total"], 4)


class ConcurrentBillTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self._tmp.name) / "concurrent.db"
        os.environ["CLEARING_DB_PATH"] = str(self.db_file)

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("CLEARING_DB_PATH", None)

    def test_concurrent_billing_gets_distinct_seq(self):
        with TestClient(app) as c:
            r = c.post("/api/transactions/batch", json=batch_payload([
                row("K1", 600, 200, date="2026-12-03"),
                row("K2", 610, 100, date="20261203"),
            ]))
            self.assertEqual(r.status_code, 200, r.text)

        results: list[tuple[int, str]] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def open_bill(spelling: str):
            try:
                with TestClient(app, raise_server_exceptions=True) as c:
                    r = c.post("/api/bills", json={"tx_date": spelling})
                    with lock:
                        results.append((r.status_code, r.text))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=open_bill, args=(spelling,))
            for spelling in ("2026-12-03", "20261203", "2026-W49-4",
                             "2026-12-03", "20261203")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 5)
        statuses = [status for status, _ in results]
        self.assertEqual(set(statuses), {201}, results)
        bill_nos = [json.loads(text)["bill_no"] for _, text in results]
        self.assertEqual(sorted(bill_nos),
                         [f"B20261203-{n:03d}" for n in range(1, 6)])

        with TestClient(app) as c:
            bills = c.get("/api/bills", params={"tx_date": "2026-12-03"}).json()
            self.assertEqual(len(bills), 5)
            self.assertEqual([b["seq"] for b in bills], [1, 2, 3, 4, 5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
