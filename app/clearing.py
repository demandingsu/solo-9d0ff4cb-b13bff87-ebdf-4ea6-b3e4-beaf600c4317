"""公交联运清分核心算法（纯函数，仅依赖标准库）。

规则（与任务约定一一对应）：

1. 每卡每天的刷卡按 ``(当天分钟, 流水号)`` 升序排列
   （流水号采用自然序，纯数字串按数值比较，避免 "10" 排在 "2" 前面）。
2. 分组采用“组首锚定”的 60 分钟窗口：以本组第一笔的当天分钟为起点，
   与组首相差 **不足 60 分钟**（``minute - start < 60``）的刷卡归入本组；
   一旦相差达到 60 分钟，该笔起另开新组。
3. 每组组票款 = 组内各笔原价的最大值（单位：分，正整数）。
4. 组票款按各笔原价比例分配：先向下取整到分；
   余下的分按“小数余数从大到小”每笔补 1 分，余数相同按流水号升序
   （与排序口径一致的自然序）。

所有金额均为整数分，使用整数除法，杜绝浮点误差；
算法保证每组各笔分款之和恰好等于组票款，且每笔分款不超过其原价。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

WINDOW_MINUTES = 60


def serial_sort_key(serial_no: Any) -> tuple:
    """流水号自然排序键。

    数字段按数值比较，非数字段按小写文本比较；
    例如 ``S-2`` < ``S-10``，``1`` < ``2`` < ``10``。
    """
    text = str(serial_no)
    key: list[tuple] = []
    for chunk in re.split(r"(\d+)", text):
        if chunk == "":
            continue
        if chunk.isdigit():
            key.append((0, int(chunk), ""))
        else:
            key.append((1, 0, chunk.lower()))
    if not key:
        key.append((2, 0, text))
    return tuple(key)


@dataclass
class AllocatedItem:
    """一笔刷卡在某张账单中的分组与分款结果。"""

    serial_no: str
    card_no: str
    tx_date: str
    minute_of_day: int
    operator: str
    original_price: int
    group_seq: int
    group_fare_cents: int
    base_share_cents: int
    bonus_cents: int
    share_cents: int
    fraction_rank: int
    seq: int = 0  # 账单内固定平铺顺序（1 起），分页即按此顺序


@dataclass
class GroupResult:
    group_seq: int
    card_no: str
    start_minute: int
    end_minute: int
    member_count: int
    group_fare_cents: int
    items: list[AllocatedItem] = field(default_factory=list)


@dataclass
class BillResult:
    groups: list[GroupResult] = field(default_factory=list)
    items: list[AllocatedItem] = field(default_factory=list)
    operator_totals: dict[str, int] = field(default_factory=dict)
    total_fare_cents: int = 0


def _allocate_group(members: Sequence[Mapping[str, Any]], group_seq: int,
                    fare: int) -> list[AllocatedItem]:
    """对一个组做比例分配与余分补分。"""
    total_weight = sum(int(m["original_price"]) for m in members)
    if total_weight <= 0:  # 入库已保证正整数，这里仅作防御
        raise ValueError("组内原价之和必须为正")

    base: list[int] = []
    remainders: list[int] = []
    for m in members:
        price = int(m["original_price"])
        numerator = fare * price
        floor_share, remainder = divmod(numerator, total_weight)
        base.append(floor_share)
        remainders.append(remainder)

    leftover = fare - sum(base)  # 需要补出的余分，0 <= leftover < 笔数

    # 补分顺序：小数余数（= remainder / total_weight，分母相同可比余数本身）
    # 从大到小；平局按流水号自然升序。
    ranked_index = sorted(
        range(len(members)),
        key=lambda i: (-remainders[i], serial_sort_key(members[i]["serial_no"])),
    )
    bonus = [0] * len(members)
    fraction_rank: list[int] = [0] * len(members)
    for rank_pos, idx in enumerate(ranked_index, start=1):
        fraction_rank[idx] = rank_pos
    for k in range(leftover):
        bonus[ranked_index[k]] = 1

    allocated: list[AllocatedItem] = []
    for i, m in enumerate(members):
        share = base[i] + bonus[i]
        allocated.append(
            AllocatedItem(
                serial_no=str(m["serial_no"]),
                card_no=str(m["card_no"]),
                tx_date=str(m["tx_date"]),
                minute_of_day=int(m["minute_of_day"]),
                operator=str(m["operator"]),
                original_price=int(m["original_price"]),
                group_seq=group_seq,
                group_fare_cents=fare,
                base_share_cents=base[i],
                bonus_cents=bonus[i],
                share_cents=share,
                fraction_rank=fraction_rank[i],
            )
        )
    return allocated


def build_bill(tx_rows: Sequence[Mapping[str, Any]]) -> BillResult:
    """对某日已成功录入的全部流水执行分组与清分。

    固定顺序（分页顺序）：卡号自然序 -> 组序号（按组首分钟先后分配）
    -> 组内 ``(当天分钟, 流水号自然序)`` -> 平铺序号 seq。
    """
    result = BillResult()

    by_card: dict[str, list[Mapping[str, Any]]] = {}
    for row in tx_rows:
        by_card.setdefault(str(row["card_no"]), []).append(row)

    group_seq = 0
    for card_no in sorted(by_card, key=serial_sort_key):
        card_rows = sorted(
            by_card[card_no],
            key=lambda r: (int(r["minute_of_day"]), serial_sort_key(r["serial_no"])),
        )

        # 组首锚定窗口切分
        chunks: list[list[Mapping[str, Any]]] = []
        current: list[Mapping[str, Any]] = []
        group_start: int | None = None
        for row in card_rows:
            minute = int(row["minute_of_day"])
            if group_start is None:
                group_start = minute
                current = [row]
            elif minute - group_start < WINDOW_MINUTES:
                current.append(row)
            else:
                chunks.append(current)
                current = [row]
                group_start = minute
        if current:
            chunks.append(current)

        for chunk in chunks:
            group_seq += 1
            fare = max(int(r["original_price"]) for r in chunk)
            items = _allocate_group(chunk, group_seq, fare)
            group = GroupResult(
                group_seq=group_seq,
                card_no=card_no,
                start_minute=int(chunk[0]["minute_of_day"]),
                end_minute=int(chunk[-1]["minute_of_day"]),
                member_count=len(chunk),
                group_fare_cents=fare,
                items=items,
            )
            result.groups.append(group)
            result.items.extend(items)

    # 账单内固定平铺序号
    for seq, item in enumerate(result.items, start=1):
        item.seq = seq

    # 各运营方应收 = 其名下各笔分款之和
    totals: dict[str, int] = {}
    for item in result.items:
        totals[item.operator] = totals.get(item.operator, 0) + item.share_cents
    result.operator_totals = dict(sorted(totals.items(), key=lambda kv: serial_sort_key(kv[0])))
    result.total_fare_cents = sum(g.group_fare_cents for g in result.groups)

    # 不变量自检（正常数据必然成立）
    assert sum(it.share_cents for it in result.items) == result.total_fare_cents
    return result
