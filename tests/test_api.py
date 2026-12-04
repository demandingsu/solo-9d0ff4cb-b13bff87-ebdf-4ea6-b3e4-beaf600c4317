"""API 端到端测试（FastAPI TestClient + 临时 SQLite 文件）。

覆盖：批量幂等/异值整批回滚、校验、开账汇总、固定顺序分页、
补传后新账重新分组、旧账快照不变、重新打开客户端（模拟重启）原样取全。
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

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


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = Path(self._tmp.name) / "test.db"
        os.environ["CLEARING_DB_PATH"] = str(self.db_file)

    def tearDown(self):
        self._tmp.cleanup()
        os.environ.pop("CLEARING_DB_PATH", None)

    def client(self):
        return TestClient(app)

    def test_health_and_docs(self):
        with self.client() as c:
            r = c.get("/api/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["status"], "ok")
            docs = c.get("/docs")
            self.assertEqual(docs.status_code, 200)
            self.assertIn("swagger", docs.text.lower())
            spec = c.get("/openapi.json")
            self.assertEqual(spec.status_code, 200)
            self.assertIn("/api/bills/{bill_no}/items", spec.json()["paths"])

    def test_batch_idempotent_and_conflict_rejects_whole_batch(self):
        with self.client() as c:
            r = c.post("/api/transactions/batch", json=batch_payload([
                row("S1", 600, 200), row("S2", 659, 100),
            ]))
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertEqual((body["received"], body["inserted"], body["ignored"]), (2, 2, 0))

            # 同号同值 -> 忽略
            r = c.post("/api/transactions/batch", json=batch_payload([row("S1", 600, 200)]))
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["inserted"], 0)
            self.assertEqual(r.json()["ignored"], 1)

            # 同号异值 + 新流水 -> 409 整批退回，新流水不得落库
            r = c.post("/api/transactions/batch", json=batch_payload([
                row("S1", 600, 999),
                row("S-NEW", 700, 50),
            ]))
            self.assertEqual(r.status_code, 409)
            err = r.json()
            self.assertEqual(err["error"], "batch_conflict")
            self.assertEqual(err["conflicts"][0]["serial_no"], "S1")

            txs = c.get("/api/transactions", params={"page_size": 100}).json()
            serials = {it["serial_no"] for it in txs["items"]}
            self.assertEqual(serials, {"S1", "S2"})
            s1 = next(it for it in txs["items"] if it["serial_no"] == "S1")
            self.assertEqual(s1["original_price"], 200)

            # 同批内同号异值同样整批退回
            r = c.post("/api/transactions/batch", json=batch_payload([
                row("DUP", 600, 100), row("DUP", 601, 200),
            ]))
            self.assertEqual(r.status_code, 409)
            txs = c.get("/api/transactions", params={"page_size": 100}).json()
            self.assertNotIn("DUP", {it["serial_no"] for it in txs["items"]})

    def test_validation_errors(self):
        with self.client() as c:
            self.assertEqual(
                c.post("/api/transactions/batch", json={"transactions": []}).status_code, 422
            )
            bad_price = batch_payload([row("S1", 600, 0)])
            self.assertEqual(c.post("/api/transactions/batch", json=bad_price).status_code, 422)
            bad_minute = batch_payload([row("S1", 1440, 100)])
            self.assertEqual(c.post("/api/transactions/batch", json=bad_minute).status_code, 422)
            bad_date = batch_payload([row("S1", 600, 100, date="2026-13-40")])
            self.assertEqual(c.post("/api/transactions/batch", json=bad_date).status_code, 422)
            # HH:MM 字符串分钟可接受
            ok = batch_payload([row("S1", "10:00", 100)])
            r = c.post("/api/transactions/batch", json=ok)
            self.assertEqual(r.status_code, 200, r.text)

    def test_bill_snapshot_backfill_regroup_and_restart(self):
        initial = [
            row("S-001", 600, 200, card="C001", operator="一公司"),
            row("S-002", 659, 100, card="C001", operator="二公司"),
            row("S-101", 480, 300, card="C002", operator="一公司"),
            row("S-102", 500, 300, card="C002", operator="二公司"),
        ]
        with self.client() as c:
            self.assertEqual(
                c.post("/api/transactions/batch", json=batch_payload(initial)).status_code, 200
            )

            # 空日期开账 -> 400
            r = c.post("/api/bills", json={"tx_date": "2026-12-04"})
            self.assertEqual(r.status_code, 400)

            # 第一账：C001 组内余数 100 vs 200，余分补给余数更大的 S-002
            r = c.post("/api/bills", json={"tx_date": "2026-12-03"})
            self.assertEqual(r.status_code, 201, r.text)
            b1 = r.json()
            self.assertEqual(b1["bill_no"], "B20261203-001")
            self.assertEqual(b1["tx_count"], 4)
            self.assertEqual(b1["group_count"], 2)
            self.assertEqual(b1["total_fare_cents"], 500)
            totals = {o["operator"]: o["receivable_cents"] for o in b1["operator_totals"]}
            self.assertEqual(totals, {"一公司": 283, "二公司": 217})

            page1 = c.get("/api/bills/B20261203-001/items",
                          params={"page": 1, "page_size": 2}).json()
            page2 = c.get("/api/bills/B20261203-001/items",
                          params={"page": 2, "page_size": 2}).json()
            self.assertEqual([it["serial_no"] for it in page1["items"]], ["S-001", "S-002"])
            self.assertEqual(
                [(it["serial_no"], it["share_cents"]) for it in page1["items"]],
                [("S-001", 133), ("S-002", 67)],
            )
            self.assertEqual([it["serial_no"] for it in page2["items"]], ["S-101", "S-102"])
            self.assertEqual(page1["total_pages"], 2)
            old_snapshot = c.get("/api/bills/B20261203-001/items",
                                 params={"page": 1, "page_size": 100}).json()

            # 补传旧刷卡：S-000 距 S-001 恰好 60 分钟（严格不足 60 才同组）；
            # S-003 落在 S-001 锚定窗口内并把组票款抬到 300；C003 为同余平局
            backfill = [
                row("S-000", 540, 500, card="C001", operator="三公司"),
                row("S-003", 630, 300, card="C001", operator="三公司"),
                row("S-201", 450, 501, card="C003", operator="三公司"),
                row("S-202", 465, 501, card="C003", operator="一公司"),
            ]
            r = c.post("/api/transactions/batch", json=batch_payload(backfill))
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["inserted"], 4)

            # 补传期间续取旧账：全量明细与补传前逐字节一致
            again = c.get("/api/bills/B20261203-001/items",
                          params={"page": 1, "page_size": 100}).json()
            self.assertEqual(json.dumps(again, sort_keys=True, ensure_ascii=False),
                             json.dumps(old_snapshot, sort_keys=True, ensure_ascii=False))
            self.assertEqual(
                c.get("/api/bills/B20261203-001").json()["operator_totals"],
                b1["operator_totals"],
            )
            # 旧账分页续取：page_size=2 逐页拼接仍等于快照
            walked = []
            for p in (1, 2):
                walked.extend(c.get("/api/bills/B20261203-001/items",
                                    params={"page": p, "page_size": 2}).json()["items"])
            self.assertEqual([it["serial_no"] for it in walked],
                             [it["serial_no"] for it in old_snapshot["items"]])

            # 新账纳入开账前全部已录入流水 -> 重新分组
            r = c.post("/api/bills", json={"date": "2026-12-03"})  # 别名 date
            self.assertEqual(r.status_code, 201, r.text)
            b2 = r.json()
            self.assertEqual(b2["bill_no"], "B20261203-002")
            self.assertEqual(b2["tx_count"], 8)
            self.assertEqual(b2["group_count"], 4)
            self.assertEqual(b2["total_fare_cents"], 1601)
            totals2 = {o["operator"]: o["receivable_cents"] for o in b2["operator_totals"]}
            self.assertEqual(totals2, {"一公司": 500, "二公司": 200, "三公司": 901})

            new_items = c.get("/api/bills/B20261203-002/items",
                              params={"page": 1, "page_size": 100}).json()["items"]
            self.assertEqual(
                [(it["seq"], it["group_no"], it["serial_no"], it["group_fare_cents"],
                  it["share_cents"], it["bonus_cents"]) for it in new_items],
                [
                    (1, 1, "S-000", 500, 500, 0),
                    (2, 2, "S-001", 300, 100, 0),
                    (3, 2, "S-003", 300, 150, 0),
                    (4, 2, "S-002", 300, 50, 0),
                    (5, 3, "S-101", 300, 150, 0),
                    (6, 3, "S-102", 300, 150, 0),
                    (7, 4, "S-201", 501, 251, 1),
                    (8, 4, "S-202", 501, 250, 0),
                ],
            )
            # C003 两笔余数相同（各 501/1002），平局按流水号 S-201 补分
            s201 = next(it for it in new_items if it["serial_no"] == "S-201")
            self.assertEqual((s201["base_share_cents"], s201["fraction_rank"]), (250, 1))

            # 分页遍历（page_size=3 -> 3 页）拼接等于全量
            pages = []
            for p in range(1, 4):
                pg = c.get("/api/bills/B20261203-002/items",
                           params={"page": p, "page_size": 3}).json()
                self.assertEqual(pg["total_pages"], 3)
                pages.extend(pg["items"])
            self.assertEqual([it["serial_no"] for it in pages],
                             [it["serial_no"] for it in new_items])

            # 分组视图与分页一致
            groups = c.get("/api/bills/B20261203-002/groups").json()["groups"]
            self.assertEqual([g["group_no"] for g in groups], [1, 2, 3, 4])
            self.assertEqual([g["card_no"] for g in groups], ["C001", "C001", "C002", "C003"])

            # 不存在账单 404
            self.assertEqual(c.get("/api/bills/NOPE").status_code, 404)

            # 账单列表含两张
            lst = c.get("/api/bills", params={"tx_date": "2026-12-03"}).json()
            self.assertEqual([b["bill_no"] for b in lst],
                             ["B20261203-001", "B20261203-002"])

        # 模拟进程重启：全新 TestClient（新连接、同一 DB 文件），两账原样取全
        with self.client() as c2:
            for bill_no, expected_count, expected_total in [
                ("B20261203-001", 4, 500),
                ("B20261203-002", 8, 1601),
            ]:
                summary = c2.get(f"/api/bills/{bill_no}")
                self.assertEqual(summary.status_code, 200)
                self.assertEqual(summary.json()["tx_count"], expected_count)
                self.assertEqual(summary.json()["total_fare_cents"], expected_total)
                full = c2.get(f"/api/bills/{bill_no}/items",
                              params={"page": 1, "page_size": 100}).json()
                self.assertEqual(full["total"], expected_count)
                self.assertEqual(
                    sum(it["share_cents"] for it in full["items"]), expected_total
                )
            old_after_restart = c2.get("/api/bills/B20261203-001/items",
                                       params={"page": 1, "page_size": 100}).json()
            self.assertEqual(
                json.dumps(old_after_restart, sort_keys=True, ensure_ascii=False),
                json.dumps(old_snapshot, sort_keys=True, ensure_ascii=False),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
