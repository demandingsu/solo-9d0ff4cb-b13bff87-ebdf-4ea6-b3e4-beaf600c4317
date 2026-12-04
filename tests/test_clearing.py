"""清分引擎单元测试：60 分钟边界、比例取整、余分排序与平局流水号。"""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.clearing import build_bill, serial_sort_key  # noqa: E402


def tx(serial, minute, price, card="C1", operator="O1", date="2026-12-03"):
    return {
        "serial_no": serial,
        "card_no": card,
        "tx_date": date,
        "minute_of_day": minute,
        "operator": operator,
        "original_price": price,
    }


def shares_by_serial(result):
    return {it.serial_no: it.share_cents for it in result.items}


class SerialSortKeyTests(unittest.TestCase):
    def test_natural_order(self):
        ordered = sorted(["S-10", "S-2", "S-1"], key=serial_sort_key)
        self.assertEqual(ordered, ["S-1", "S-2", "S-10"])

    def test_numeric_strings(self):
        self.assertEqual(sorted(["10", "2", "1"], key=serial_sort_key), ["1", "2", "10"])


class GroupWindowTests(unittest.TestCase):
    def test_strict_60_minute_boundary(self):
        # 0 / 59 同组；60 恰好满 60 分钟 -> 新组；119 与组首 60 差 59 同组；120 再开组
        rows = [
            tx("T0", 0, 100),
            tx("T59", 59, 100),
            tx("T60", 60, 100),
            tx("T119", 119, 100),
            tx("T120", 120, 100),
        ]
        result = build_bill(rows)
        self.assertEqual([g.member_count for g in result.groups], [2, 2, 1])
        self.assertEqual([g.start_minute for g in result.groups], [0, 60, 120])
        self.assertEqual(
            [[it.serial_no for it in g.items] for g in result.groups],
            [["T0", "T59"], ["T60", "T119"], ["T120"]],
        )

    def test_same_minute_sorted_by_serial(self):
        rows = [tx("S9", 600, 100), tx("S1", 600, 100), tx("S10", 600, 100)]
        result = build_bill(rows)
        self.assertEqual([it.serial_no for it in result.items], ["S1", "S9", "S10"])

    def test_cards_grouped_independently_and_ordered(self):
        rows = [
            tx("A1", 100, 100, card="C2"),
            tx("B1", 100, 100, card="C1"),
        ]
        result = build_bill(rows)
        self.assertEqual([g.card_no for g in result.groups], ["C1", "C2"])
        self.assertEqual(result.items[0].card_no, "C1")


class AllocationTests(unittest.TestCase):
    def test_single_member_gets_full_fare(self):
        result = build_bill([tx("S1", 600, 500)])
        self.assertEqual(shares_by_serial(result), {"S1": 500})
        self.assertEqual(result.total_fare_cents, 500)

    def test_equal_fractions_tie_break_by_serial(self):
        # 两笔原价相同且为奇数：G=301，权重和 602，每笔精确份额 150.5，
        # 取整 150/150，余 1 分；两者小数余数完全相同 -> 流水号小者补分
        rows = [
            tx("S-002", 465, 301, operator="二公司", card="C003"),
            tx("S-001", 450, 301, operator="一公司", card="C003"),
        ]
        result = build_bill(rows)
        self.assertEqual(result.groups[0].group_fare_cents, 301)
        self.assertEqual(shares_by_serial(result), {"S-001": 151, "S-002": 150})
        s1 = next(it for it in result.items if it.serial_no == "S-001")
        s2 = next(it for it in result.items if it.serial_no == "S-002")
        self.assertEqual((s1.base_share_cents, s1.bonus_cents, s1.fraction_rank), (150, 1, 1))
        self.assertEqual((s2.base_share_cents, s2.bonus_cents, s2.fraction_rank), (150, 0, 2))

    def test_remainder_priority_beats_serial_order(self):
        # G=200，权重 200/100：
        # S-001(p200): 40000//300=133 余 100（小数 1/3）
        # S-002(p100): 20000//300=66 余 200（小数 2/3）
        # 余 1 分必须补给余数更大的 S-002 —— 即使其流水号更大
        rows = [
            tx("S-001", 600, 200, operator="一公司"),
            tx("S-002", 659, 100, operator="二公司"),
        ]
        result = build_bill(rows)
        self.assertEqual(shares_by_serial(result), {"S-001": 133, "S-002": 67})
        s2 = next(it for it in result.items if it.serial_no == "S-002")
        self.assertEqual((s2.base_share_cents, s2.bonus_cents, s2.fraction_rank), (66, 1, 1))

    def test_remainder_ranking_overrides_serial(self):
        # G=200；p=100 -> 66.667（余 200/300），p=200 -> 133.333（余 100/300）
        # 余 1 分补给余数更大的小原价笔 S-201
        rows = [
            tx("S-202", 465, 200, card="C003", operator="一公司"),
            tx("S-201", 450, 100, card="C003", operator="三公司"),
        ]
        result = build_bill(rows)
        self.assertEqual(shares_by_serial(result), {"S-201": 67, "S-202": 133})

    def test_exact_tie_three_way_serial_order(self):
        # 三笔原价均为 1：组票款 G=1，每笔精确份额 1/3，floor 全 0，
        # 余 1 分；三个余数完全相同 -> 自然序最小流水号 A1 得这 1 分
        rows = [tx("Z9", 600, 1), tx("A1", 600, 1), tx("M5", 600, 1)]
        result = build_bill(rows)
        self.assertEqual(shares_by_serial(result), {"A1": 1, "M5": 0, "Z9": 0})

    def test_exact_proportions_no_leftover(self):
        rows = [tx("S1", 600, 200), tx("S2", 630, 300), tx("S3", 659, 100)]
        # G=300, S=600 -> 恰好 100/150/50
        result = build_bill(rows)
        self.assertEqual(
            shares_by_serial(result), {"S1": 100, "S2": 150, "S3": 50}
        )
        self.assertTrue(all(it.bonus_cents == 0 for it in result.items))

    def test_operator_totals_and_flat_seq(self):
        rows = [
            tx("S-001", 600, 200, operator="一公司"),
            tx("S-002", 659, 100, operator="二公司"),
            tx("S-101", 480, 300, card="C002", operator="一公司"),
            tx("S-102", 500, 300, card="C002", operator="二公司"),
        ]
        result = build_bill(rows)
        self.assertEqual([it.seq for it in result.items], [1, 2, 3, 4])
        self.assertEqual(
            shares_by_serial(result),
            {"S-001": 133, "S-002": 67, "S-101": 150, "S-102": 150},
        )
        self.assertEqual(
            result.operator_totals, {"一公司": 283, "二公司": 217}
        )
        self.assertEqual(result.total_fare_cents, 500)


class InvariantPropertyTests(unittest.TestCase):
    def test_random_groups_sum_and_cap(self):
        rng = random.Random(20261203)
        for _ in range(2000):
            card = f"C{rng.randint(1, 5)}"
            n = rng.randint(1, 8)
            base_minute = rng.randint(0, 1300)
            rows = []
            minute = base_minute
            for i in range(n):
                minute += rng.randint(0, 70)
                if minute > 1439:
                    minute = rng.randint(0, 1439)
                rows.append(tx(
                    f"S{rng.randint(0, 99999):05d}-{i}",
                    minute,
                    rng.randint(1, 5000),
                    card=card,
                    operator=f"O{rng.randint(1, 4)}",
                ))
            result = build_bill(rows)

            # 每组：分款之和 == 组票款；每笔分款 <= 原价；分款为非负整数
            for g in result.groups:
                self.assertEqual(sum(it.share_cents for it in g.items), g.group_fare_cents)
                self.assertEqual(g.group_fare_cents, max(it.original_price for it in g.items))
                for it in g.items:
                    self.assertIsInstance(it.share_cents, int)
                    self.assertGreaterEqual(it.share_cents, 0)
                    self.assertLessEqual(it.share_cents, it.original_price)
                # 补分总数 == 余分池
                self.assertEqual(
                    sum(it.bonus_cents for it in g.items),
                    g.group_fare_cents - sum(it.base_share_cents for it in g.items),
                )
            self.assertEqual(
                sum(it.share_cents for it in result.items), result.total_fare_cents
            )
            # 平铺 seq 连续唯一
            self.assertEqual([it.seq for it in result.items], list(range(1, len(result.items) + 1)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
