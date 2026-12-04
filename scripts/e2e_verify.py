#!/usr/bin/env python3
"""公交联运清分服务 —— 端到端实测脚本（仅使用 Python 标准库）。

剧情（日期 2026-12-03）：
  1. 首批 4 笔刷卡 -> 开第一账 B20261203-001（含“余分按余数大小”案例）；
  2. 校验同号同值忽略、同号异值整批退回（含同批内冲突）；
  3. 补传 4 笔旧刷卡（含恰好相隔 60 分钟的边界笔、窗内并入笔、同余平局笔）；
  4. 补传期间逐页续取旧账，与补传前快照逐字段一致；
  5. 开第二账 B20261203-002，验证重新分组/重新分款与新的运营方合计；
  6. 固定顺序分页遍历全部明细；
  7. 快照落盘，供 ``--verify-restart`` 在服务重启后比对“原样取全”。

用法：
  python3 scripts/e2e_verify.py --base http://127.0.0.1:8000 \
      --snapshot /tmp/clearing-demo/snapshot.json
  # 重启服务（或 docker compose restart）后：
  python3 scripts/e2e_verify.py --verify-restart \
      --snapshot /tmp/clearing-demo/snapshot.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DATE = "2026-12-03"

INITIAL = [
    {"serial_no": "S-001", "card_no": "C001", "tx_date": DATE, "minute_of_day": 600,
     "operator": "一公司", "original_price": 200},
    {"serial_no": "S-002", "card_no": "C001", "tx_date": DATE, "minute_of_day": 659,
     "operator": "二公司", "original_price": 100},
    {"serial_no": "S-101", "card_no": "C002", "tx_date": DATE, "minute_of_day": 480,
     "operator": "一公司", "original_price": 300},
    {"serial_no": "S-102", "card_no": "C002", "tx_date": DATE, "minute_of_day": 500,
     "operator": "二公司", "original_price": 300},
]

BACKFILL = [
    {"serial_no": "S-000", "card_no": "C001", "tx_date": DATE, "minute_of_day": 540,
     "operator": "三公司", "original_price": 500},   # 与 S-001 恰好相差 60 分钟
    {"serial_no": "S-003", "card_no": "C001", "tx_date": DATE, "minute_of_day": 630,
     "operator": "三公司", "original_price": 300},   # 落入 S-001 锚定窗口，抬高效价
    {"serial_no": "S-201", "card_no": "C003", "tx_date": DATE, "minute_of_day": 450,
     "operator": "三公司", "original_price": 501},   # 与 S-202 同余，平局按流水号
    {"serial_no": "S-202", "card_no": "C003", "tx_date": DATE, "minute_of_day": 465,
     "operator": "一公司", "original_price": 501},
]

EXPECT_BILL1_TOTALS = {"一公司": 283, "二公司": 217}
EXPECT_BILL2_TOTALS = {"一公司": 500, "二公司": 200, "三公司": 901}
EXPECT_BILL1_ROWS = [
    (1, 1, "S-001", 200, 133, 0, 133, 2),
    (2, 1, "S-002", 200, 66, 1, 67, 1),
    (3, 2, "S-101", 300, 150, 0, 150, 1),
    (4, 2, "S-102", 300, 150, 0, 150, 2),
]
EXPECT_BILL2_ROWS = [
    (1, 1, "S-000", 500, 500, 0, 500, 1),
    (2, 2, "S-001", 300, 100, 0, 100, 1),
    (3, 2, "S-003", 300, 150, 0, 150, 3),
    (4, 2, "S-002", 300, 50, 0, 50, 2),
    (5, 3, "S-101", 300, 150, 0, 150, 1),
    (6, 3, "S-102", 300, 150, 0, 150, 2),
    (7, 4, "S-201", 501, 250, 1, 251, 1),
    (8, 4, "S-202", 501, 250, 0, 250, 2),
]


class Reporter:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures = []

    def check(self, name, cond, detail=""):
        if cond:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed += 1
            self.failures.append((name, detail))
            print(f"  ❌ {name}\n     {detail}")

    def section(self, title):
        print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


def call(base, method, path, body=None, query=None, timeout=20):
    url = base.rstrip("/") + path
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        status = exc.code
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw
    return status, parsed


def wait_for_health(base, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            status, data = call(base, "GET", "/api/health")
            if status == 200 and isinstance(data, dict) and data.get("status") == "ok":
                return data
            last = (status, data)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.5)
    raise RuntimeError(f"服务在 {timeout}s 内未就绪：{last}")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def fetch_all_items(base, bill_no, page_size=100):
    """按固定顺序逐页取全某账单明细。"""
    first_status, first = call(base, "GET", f"/api/bills/{bill_no}/items",
                                query={"page": 1, "page_size": page_size})
    if first_status != 200:
        raise RuntimeError(f"取 {bill_no} 首页失败：{first_status} {first}")
    pages = [first]
    total_pages = first["total_pages"]
    for page in range(2, total_pages + 1):
        status, data = call(base, "GET", f"/api/bills/{bill_no}/items",
                           query={"page": page, "page_size": page_size})
        if status != 200:
            raise RuntimeError(f"取 {bill_no} 第 {page} 页失败：{status} {data}")
        pages.append(data)
    items = [it for p in pages for it in p["items"]]
    return first, pages, items


def run_scenario(base: str, snapshot_path: Path, rep: Reporter):
    rep.section("步骤 0：健康检查与 /docs")
    health = wait_for_health(base)
    print(f"  health = {health}")
    rep.check("GET /api/health 返回 ok", health.get("status") == "ok")
    docs_status, docs_html = call(base, "GET", "/docs")
    rep.check("GET /docs 返回 Swagger UI（200 且含 swagger）",
              docs_status == 200 and isinstance(docs_html, str) and "swagger" in docs_html.lower(),
              f"status={docs_status}")
    spec_status, spec = call(base, "GET", "/openapi.json")
    paths = set(spec.get("paths", {}).keys()) if isinstance(spec, dict) else set()
    rep.check("OpenAPI 包含录入/开账/分页路由",
               {"/api/transactions/batch", "/api/bills",
                "/api/bills/{bill_no}/items"} <= paths,
               f"paths={sorted(paths)}")

    rep.section("步骤 1：首批 4 笔刷卡批量录入")
    status, data = call(base, "POST", "/api/transactions/batch",
                        body={"transactions": INITIAL})
    print(f"  POST /api/transactions/batch -> {status} {data}")
    rep.check("首批录入 200 且 inserted=4",
              status == 200 and data.get("inserted") == 4 and data.get("received") == 4,
              str(data))

    rep.section("步骤 2：同号同值忽略")
    status, data = call(base, "POST", "/api/transactions/batch",
                        body={"transactions": [INITIAL[0]]})
    print(f"  重复 S-001(同值) -> {status} {data}")
    rep.check("同号同值：inserted=0 ignored=1",
              status == 200 and data.get("inserted") == 0 and data.get("ignored") == 1,
              str(data))

    rep.section("步骤 3：同号异值整批退回（库内冲突 + 夹带新流水）")
    conflict_batch = [
        {"serial_no": "S-001", "card_no": "C001", "tx_date": DATE, "minute_of_day": 600,
         "operator": "一公司", "original_price": 999},
        {"serial_no": "S-EVIL", "card_no": "C009", "tx_date": DATE, "minute_of_day": 700,
         "operator": "二公司", "original_price": 50},
    ]
    status, data = call(base, "POST", "/api/transactions/batch",
                        body={"transactions": conflict_batch})
    print(f"  异值冲突批 -> {status} {json.dumps(data, ensure_ascii=False)}")
    rep.check("异值批次返回 409 batch_conflict",
              status == 409 and isinstance(data, dict) and data.get("error") == "batch_conflict"
              and data["conflicts"][0]["serial_no"] == "S-001", str(data))
    status, txs = call(base, "GET", "/api/transactions", query={"tx_date": DATE, "page_size": 500})
    serials = {it["serial_no"]: it for it in txs["items"]}
    rep.check("整批回滚：夹带的 S-EVIL 未落库", "S-EVIL" not in serials, str(sorted(serials)))
    rep.check("回滚后 S-001 原价仍为 200 分",
              serials.get("S-001", {}).get("original_price") == 200, str(serials.get("S-001")))

    rep.section("步骤 4：同批内同号异值也整批退回")
    status, data = call(base, "POST", "/api/transactions/batch", body={"transactions": [
        {"serial_no": "DUP", "card_no": "C1", "tx_date": DATE, "minute_of_day": 600,
         "operator": "O1", "original_price": 100},
        {"serial_no": "DUP", "card_no": "C1", "tx_date": DATE, "minute_of_day": 601,
         "operator": "O1", "original_price": 200},
    ]})
    print(f"  批内冲突 -> {status} {data.get('error') if isinstance(data, dict) else data}")
    rep.check("批内同号异值返回 409", status == 409, str(data))
    _, txs = call(base, "GET", "/api/transactions", query={"tx_date": DATE, "page_size": 500})
    rep.check("批内冲突流水 DUP 未落库",
              all(it["serial_no"] != "DUP" for it in txs["items"]))

    rep.section("步骤 5：开第一账 B20261203-001（冻结 4 笔）")
    status, b1 = call(base, "POST", "/api/bills", body={"tx_date": DATE})
    print(f"  POST /api/bills -> {status}")
    print(f"  账单号={b1.get('bill_no')} 流水={b1.get('tx_count')} 组={b1.get('group_count')} "
          f"票款合计={b1.get('total_fare_cents')} 分")
    for o in b1.get("operator_totals", []):
        print(f"    运营方 {o['operator']}: 应收 {o['receivable_cents']} 分 "
              f"（{o['tx_count']} 笔）")
    rep.check("第一账账单号 B20261203-001", b1.get("bill_no") == "B20261203-001", str(b1))
    rep.check("第一账 4 笔 / 2 组 / 合计 500 分",
              (b1.get("tx_count"), b1.get("group_count"), b1.get("total_fare_cents")) == (4, 2, 500),
              str(b1))
    t1 = {o["operator"]: o["receivable_cents"] for o in b1["operator_totals"]}
    rep.check("第一账运营方合计 一283/二217（余分给余数更大的 S-002）",
              t1 == EXPECT_BILL1_TOTALS, str(t1))

    rep.section("步骤 6：第一账固定顺序分页（page_size=2，先续两页）")
    _, p1a = call(base, "GET", "/api/bills/B20261203-001/items",
                  query={"page": 1, "page_size": 2})
    _, p1b = call(base, "GET", "/api/bills/B20261203-001/items",
                  query={"page": 2, "page_size": 2})
    print("  第1页:", [(it["seq"], it["serial_no"], it["group_no"], it["share_cents"])
                      for it in p1a["items"]])
    print("  第2页:", [(it["seq"], it["serial_no"], it["group_no"], it["share_cents"])
                      for it in p1b["items"]])
    rep.check("第1页为 S-001/S-002 且分款 133/67",
              [(it["serial_no"], it["share_cents"]) for it in p1a["items"]]
              == [("S-001", 133), ("S-002", 67)], str(p1a["items"]))
    rep.check("第2页为 S-101/S-102 且各 150",
              [(it["serial_no"], it["share_cents"]) for it in p1b["items"]]
              == [("S-101", 150), ("S-102", 150)], str(p1b["items"]))
    rep.check("total_pages=2 且顺序说明存在", p1a["total_pages"] == 2 and bool(p1a["fixed_order"]))

    _, b1_first_page, b1_items = fetch_all_items(base, "B20261203-001")
    rep.check("第一账全量 4 行且字段级预期一致",
              [(it["seq"], it["group_no"], it["serial_no"], it["group_fare_cents"],
                it["base_share_cents"], it["bonus_cents"], it["share_cents"],
                it["fraction_rank"]) for it in b1_items] == EXPECT_BILL1_ROWS,
              str([(it["seq"], it["serial_no"], it["share_cents"]) for it in b1_items]))
    rep.check("第一账各笔分款之和=500", sum(it["share_cents"] for it in b1_items) == 500)

    rep.section("步骤 7：离线机补传 4 笔旧刷卡")
    status, data = call(base, "POST", "/api/transactions/batch",
                        body={"transactions": BACKFILL})
    print(f"  补传批次 -> {status} {data}")
    rep.check("补传批次 inserted=4", status == 200 and data.get("inserted") == 4, str(data))

    rep.section("步骤 8：补传期间续取原账 —— 旧账分页与快照逐字段一致")
    _, b1_again_pages, b1_again = fetch_all_items(base, "B20261203-001")
    rep.check("旧账全量明细与补传前完全一致",
              canonical(b1_again) == canonical(b1_items),
              "旧账快照发生变化！")
    status, b1_summary_again = call(base, "GET", "/api/bills/B20261203-001")
    rep.check("旧账汇总（运营方合计）不变",
              canonical(b1_summary_again["operator_totals"]) == canonical(b1["operator_totals"]),
              f"{b1_summary_again.get('operator_totals')}")
    # 用 page_size=2 重新逐页续取，验证分页本身稳定
    walked = []
    for page in range(1, 3):
        _, pg = call(base, "GET", "/api/bills/B20261203-001/items",
                     query={"page": page, "page_size": 2})
        walked.extend(pg["items"])
    rep.check("旧账 page_size=2 逐页续取拼接顺序不变",
              [it["serial_no"] for it in walked] == [it["serial_no"] for it in b1_items])

    rep.section("步骤 9：开第二账（新账纳入开账前全部 8 笔已录入流水）")
    status, b2 = call(base, "POST", "/api/bills", body={"date": DATE})  # 别名 date
    print(f"  POST /api/bills {{date}} -> {status}")
    print(f"  账单号={b2.get('bill_no')} 流水={b2.get('tx_count')} 组={b2.get('group_count')} "
          f"票款合计={b2.get('total_fare_cents')} 分")
    for o in b2.get("operator_totals", []):
        print(f"    运营方 {o['operator']}: 应收 {o['receivable_cents']} 分 "
              f"（{o['tx_count']} 笔）")
    rep.check("第二账账单号 B20261203-002", b2.get("bill_no") == "B20261203-002", str(b2))
    rep.check("第二账 8 笔 / 4 组 / 合计 1601 分",
              (b2.get("tx_count"), b2.get("group_count"), b2.get("total_fare_cents"))
              == (8, 4, 1601), str(b2))
    t2 = {o["operator"]: o["receivable_cents"] for o in b2["operator_totals"]}
    rep.check("第二账运营方合计 一500/二200/三901", t2 == EXPECT_BILL2_TOTALS, str(t2))

    rep.section("步骤 10：第二账固定顺序分页（page_size=3 走 3 页）与重新分组证据")
    _, b2_first_page, b2_items = fetch_all_items(base, "B20261203-002")
    rep.check("第二账 8 行字段级预期一致（含 60 分钟边界拆组/窗内并入/同余平局）",
              [(it["seq"], it["group_no"], it["serial_no"], it["group_fare_cents"],
                it["base_share_cents"], it["bonus_cents"], it["share_cents"],
                it["fraction_rank"]) for it in b2_items] == EXPECT_BILL2_ROWS,
              str([(it["seq"], it["group_no"], it["serial_no"], it["share_cents"])
                   for it in b2_items]))
    rep.check("第二账各笔分款之和=1601", sum(it["share_cents"] for it in b2_items) == 1601)

    walked2 = []
    for page in range(1, 4):
        status, pg = call(base, "GET", "/api/bills/B20261203-002/items",
                          query={"page": page, "page_size": 3})
        rep.check(f"第二账第 {page} 页 200 且 total_pages=3",
                  status == 200 and pg["total_pages"] == 3, str(pg))
        walked2.extend(pg["items"])
    rep.check("分页拼接与全量固定顺序完全一致",
              canonical(walked2) == canonical(b2_items))

    _, groups = call(base, "GET", "/api/bills/B20261203-002/groups")
    group_brief = [(g["group_no"], g["card_no"], g["start_minute"], g["end_minute"],
                    g["member_count"], g["group_fare_cents"]) for g in groups["groups"]]
    print("  分组视图:", group_brief)
    rep.check("分组结构 = C001[540]  singleton / C001[600-659] 3笔 fare300 / "
              "C002[480-500] 2笔 / C003[450-465] 2笔 fare501",
              group_brief == [
                  (1, "C001", 540, 540, 1, 500),
                  (2, "C001", 600, 659, 3, 300),
                  (3, "C002", 480, 500, 2, 300),
                  (4, "C003", 450, 465, 2, 501),
              ], str(group_brief))

    rep.section("步骤 11：账单列表与 404")
    _, bills = call(base, "GET", "/api/bills", query={"tx_date": DATE})
    rep.check("当日账单列表按序为 -001、-002",
              [b["bill_no"] for b in bills] == ["B20261203-001", "B20261203-002"], str(bills))
    status, _ = call(base, "GET", "/api/bills/NO-SUCH-BILL")
    rep.check("不存在账单返回 404", status == 404, f"status={status}")

    rep.section("步骤 11b：三种日期写法（YYYY-MM-DD / YYYYMMDD / YYYY-Www-D）同日等价")
    # 换一个自然日 2026-12-04，三种写法各录一笔（同卡、60 分钟内应成一组）
    mixed = [
        {"serial_no": "M-1", "card_no": "CM", "tx_date": "2026-12-04",
         "minute_of_day": 600, "operator": "一公司", "original_price": 200},
        {"serial_no": "M-2", "card_no": "CM", "tx_date": "20261204",
         "minute_of_day": 610, "operator": "二公司", "original_price": 100},
        {"serial_no": "M-3", "card_no": "CM", "tx_date": "2026-W49-5",
         "minute_of_day": 620, "operator": "三公司", "original_price": 100},
    ]
    status, data = call(base, "POST", "/api/transactions/batch",
                        body={"transactions": mixed})
    rep.check("混写法 3 笔录入成功 inserted=3",
              status == 200 and data.get("inserted") == 3, str(data))
    for spelling in ("2026-12-04", "20261204", "2026-W49-5"):
        status, page = call(base, "GET", "/api/transactions",
                            query={"tx_date": spelling, "page_size": 100})
        serials = {it["serial_no"] for it in page["items"]}
        rep.check(f"按日查询 {spelling} 查全同自然日 3 笔",
                  status == 200 and serials == {"M-1", "M-2", "M-3"}, str(serials))
    # 用紧凑写法开账：不再 500，且 3 笔一起清分成 1 组、票款 200
    status, bm = call(base, "POST", "/api/bills", body={"tx_date": "20261204"})
    rep.check("紧凑日期开账 201（修复前为 500 撞号）", status == 201, str(bm))
    rep.check("混写法同自然日一次开账：3 笔 / 1 组 / 200 分，账期归一为 YYYY-MM-DD",
              status == 201 and (bm.get("tx_count"), bm.get("group_count"),
                                 bm.get("total_fare_cents"), bm.get("tx_date"))
              == (3, 1, 200, "2026-12-04"), str(bm))
    # 再用周日期写法开第二账：续号 -002，账单号不撞
    status, bm2 = call(base, "POST", "/api/bills", body={"tx_date": "2026-W49-5"})
    rep.check("周日期写法再开账 -> B20261204-002 续号成功",
              status == 201 and bm2.get("bill_no") == "B20261204-002", str(bm2))
    status, day_bills = call(base, "GET", "/api/bills", query={"tx_date": "2026-12-04"})
    rep.check("按自然日列出两张新账",
              [b["bill_no"] for b in day_bills] == ["B20261204-001", "B20261204-002"],
              str(day_bills))
    # 非法日期写法：422/400，而不是 500
    status, _ = call(base, "POST", "/api/bills", body={"tx_date": "2026-W54-1"})
    rep.check("非法周日期开账返回 422", status == 422, f"status={status}")
    status, _ = call(base, "GET", "/api/transactions", query={"tx_date": "nonsense"})
    rep.check("非法日期查询返回 400", status == 400, f"status={status}")

    rep.section("步骤 12：落盘快照（供重启后比对）")
    snapshot = {
        "base": base,
        "date": DATE,
        "bill1_summary": b1,
        "bill1_full_page": b1_first_page,
        "bill1_items": b1_items,
        "bill2_summary": b2,
        "bill2_full_page": b2_first_page,
        "bill2_items": b2_items,
        "sha256_bill1_items": hashlib.sha256(canonical(b1_items).encode()).hexdigest(),
        "sha256_bill2_items": hashlib.sha256(canonical(b2_items).encode()).hexdigest(),
    }
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  快照已写入 {snapshot_path}")
    print(f"  sha256(bill1 items) = {snapshot['sha256_bill1_items']}")
    print(f"  sha256(bill2 items) = {snapshot['sha256_bill2_items']}")

    print(f"\n结果：{rep.passed} 项通过，{rep.failed} 项失败")
    return rep.failed == 0


def verify_restart(base: str, snapshot_path: Path, rep: Reporter):
    rep.section("重启后校验：新进程/新连接从 SQLite 原样取全两账")
    snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
    wait_for_health(base)

    for bill_no, key_sum, expected_total, expected_count in [
        ("B20261203-001", "bill1", 500, 4),
        ("B20261203-002", "bill2", 1601, 8),
    ]:
        status, summary = call(base, "GET", f"/api/bills/{bill_no}")
        rep.check(f"{bill_no} 汇总 200 且笔数/合计不变",
                  status == 200 and summary["tx_count"] == expected_count
                  and summary["total_fare_cents"] == expected_total,
                  f"status={status} summary={summary}")
        rep.check(f"{bill_no} 运营方合计与开账时一致",
                  canonical(summary["operator_totals"])
                  == canonical(snap[f"{key_sum}_summary"]["operator_totals"]),
                  f"{summary.get('operator_totals')}")
        _, _, items = fetch_all_items(base, bill_no)
        digest = hashlib.sha256(canonical(items).encode()).hexdigest()
        rep.check(f"{bill_no} 全量明细与重启前逐字段一致（sha256）",
                  digest == snap[f"sha256_{key_sum}_items"],
                  f"new={digest} old={snap[f'sha256_{key_sum}_items']}")
        rep.check(f"{bill_no} 分款总和仍为 {expected_total} 分",
                  sum(it["share_cents"] for it in items) == expected_total)
        # 小页续取仍可用
        status, pg = call(base, "GET", f"/api/bills/{bill_no}/items",
                          query={"page": 1, "page_size": 2})
        rep.check(f"{bill_no} 重启后分页首页可用",
                  status == 200 and len(pg["items"]) == min(2, expected_count), str(pg)[:200])

    print(f"\n重启校验结果：{rep.passed} 项通过，{rep.failed} 项失败")
    return rep.failed == 0


def main():
    parser = argparse.ArgumentParser(description="清分服务端到端实测")
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    parser.add_argument("--snapshot", default="/tmp/clearing-demo/snapshot.json")
    parser.add_argument("--verify-restart", action="store_true")
    args = parser.parse_args()

    rep = Reporter()
    snapshot_path = Path(args.snapshot)
    try:
        if args.verify_restart:
            ok = verify_restart(args.base, snapshot_path, rep)
        else:
            ok = run_scenario(args.base, snapshot_path, rep)
    except Exception as exc:  # noqa: BLE001
        print(f"\n脚本异常中止：{type(exc).__name__}: {exc}")
        ok = False

    if rep.failures:
        print("\n失败项：")
        for name, detail in rep.failures:
            print(f" - {name}: {detail[:300]}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
