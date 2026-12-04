#!/usr/bin/env python3
"""旧库迁移端到端实测（仅标准库）：针对混有三种日期写法的修复前旧库。

前置：服务已用旧库文件启动（CLEARING_DB_PATH 指向 build_legacy_db.py 的产物），
启动时 app  lifespan 自动完成补列迁移。

核对项：
1. 三种写法按日查流水都查全同一自然日 5 笔；
2. 旧账 B20261203-001 凭原号查到的汇总、逐页明细与造数时完全一致；
3. 新账从该自然日历史最大账序续号 -> B20261203-002，纳入全部 5 笔一起清分；
4. 紧凑/周日期写法开账不再 500；非法日期返回 422/400。

用法：
  python3 -I scripts/legacy/verify_legacy_db.py --base http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DAY = "2026-12-03"
SPELLINGS = ("2026-12-03", "20261203", "2026-W49-4")
LEGACY_BILL = "B20261203-001"
EXPECTED_LEGACY_ITEMS = [
    {"seq": 1, "group_no": 1, "serial_no": "L-001", "tx_date": "20261203",
     "share_cents": 133, "bonus_cents": 0},
    {"seq": 2, "group_no": 1, "serial_no": "L-002", "tx_date": "20261203",
     "share_cents": 67, "bonus_cents": 1},
]
EXPECTED_LEGACY_TOTALS = {"一公司": 133, "二公司": 67}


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
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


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


def main() -> int:
    parser = argparse.ArgumentParser(description="旧库迁移端到端实测")
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base
    passed = failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✅ {name}")
        else:
            failed += 1
            print(f"  ❌ {name}\n     {detail}")

    wait_for_health(base)
    print("=" * 72, "\n1. 三种写法按日查流水（迁移后应查全同一自然日 5 笔）\n", "=" * 72)
    for spelling in SPELLINGS:
        status, page = call(base, "GET", "/api/transactions",
                            query={"tx_date": spelling, "page_size": 100})
        serials = sorted(it["serial_no"] for it in page["items"])
        days_ok = all(it["day"] == DAY for it in page["items"])
        check(f"GET /api/transactions?tx_date={spelling} -> 5 笔且 day 全归一",
              status == 200 and page["total"] == 5
              and serials == ["L-001", "L-002", "L-003", "L-004", "L-005"]
              and days_ok, str(page)[:300])

    print("=" * 72, "\n2. 旧账凭原号：汇总与逐页明细保持原样\n", "=" * 72)
    status, summary = call(base, "GET", f"/api/bills/{LEGACY_BILL}")
    totals = {o["operator"]: o["receivable_cents"] for o in summary["operator_totals"]}
    check("旧账汇总 200：2 笔 / 1 组 / 200 分 / 运营方 133+67，账期列保留旧写法",
          status == 200 and summary["tx_count"] == 2
          and summary["group_count"] == 1
          and summary["total_fare_cents"] == 200
          and summary["tx_date"] == "20261203"
          and totals == EXPECTED_LEGACY_TOTALS, str(summary))
    walked = []
    for page_no in (1, 2):
        status, pg = call(base, "GET", f"/api/bills/{LEGACY_BILL}/items",
                          query={"page": page_no, "page_size": 1})
        check(f"旧账第 {page_no} 页可续取（page_size=1）",
              status == 200 and len(pg["items"]) == 1 and pg["total_pages"] == 2,
              str(pg)[:200])
        walked.extend(pg["items"])
    slim = [{"seq": it["seq"], "group_no": it["group_no"],
             "serial_no": it["serial_no"], "tx_date": it["tx_date"],
             "share_cents": it["share_cents"], "bonus_cents": it["bonus_cents"]}
            for it in walked]
    check("旧账两页拼接与迁移前快照逐字段一致", slim == EXPECTED_LEGACY_ITEMS, str(slim))

    print("=" * 72, "\n3. 新账从历史最大账序续号，全部 5 笔一起分组清分\n", "=" * 72)
    # 动态计算下一个账序，使脚本可重复运行（重复跑会再开一张账，序号顺延）
    status, existing = call(base, "GET", "/api/bills", query={"tx_date": DAY})
    next_seq = len(existing) + 1
    expected_bill_no = f"B20261203-{next_seq:03d}"
    status, new_bill = call(base, "POST", "/api/bills",
                            body={"tx_date": "2026-W49-4"})
    check("周日期写法开账 201（修复前可能 500）", status == 201, str(new_bill))
    check(f"新账号 {expected_bill_no}（从该自然日历史最大账序续号），账期 YYYY-MM-DD，含 5 笔",
          new_bill.get("bill_no") == expected_bill_no
          and new_bill.get("tx_date") == DAY
          and new_bill.get("seq") == next_seq
          and new_bill.get("tx_count") == 5, str(new_bill))
    status, items_page = call(base, "GET", f"/api/bills/{expected_bill_no}/items",
                              query={"page": 1, "page_size": 100})
    item_serials = {it["serial_no"] for it in items_page["items"]}
    check("新账明细覆盖全部 5 笔（含旧账漏算的 L-003/004/005）",
          item_serials == {"L-001", "L-002", "L-003", "L-004", "L-005"},
          str(item_serials))
    check("新账分款总和守恒",
          sum(it["share_cents"] for it in items_page["items"])
          == new_bill["total_fare_cents"])

    print("=" * 72, "\n4. 账单列表与错误码\n", "=" * 72)
    status, bills = call(base, "GET", "/api/bills", query={"tx_date": "20261203"})
    expected_nos = [f"B20261203-{n:03d}" for n in range(1, next_seq + 1)]
    check("按自然日列出全部账单且按账序升序",
          [b["bill_no"] for b in bills] == expected_nos, str(bills))
    # 开过新账后，旧账汇总/明细仍原样
    status, old_again = call(base, "GET", f"/api/bills/{LEGACY_BILL}/items",
                             query={"page": 1, "page_size": 100})
    old_slim = [{"seq": it["seq"], "group_no": it["group_no"],
                 "serial_no": it["serial_no"], "tx_date": it["tx_date"],
                 "share_cents": it["share_cents"], "bonus_cents": it["bonus_cents"]}
                for it in old_again["items"]]
    check("新账开完后旧账明细仍与迁移前快照逐字段一致",
          old_slim == EXPECTED_LEGACY_ITEMS, str(old_slim))
    status, _ = call(base, "POST", "/api/bills", body={"tx_date": "2026-W54-1"})
    check("非法周日期开账 422 而非 500", status == 422, f"status={status}")
    status, _ = call(base, "GET", "/api/bills", query={"tx_date": "nonsense"})
    check("非法日期查账单 400 而非 500", status == 400, f"status={status}")

    print(f"\n结果：{passed} 项通过，{failed} 项失败")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
