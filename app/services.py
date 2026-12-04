"""业务服务：批量录入、按日开账快照、账单与明细分页查询。"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass

from .clearing import build_bill
from .database import immediate_transaction
from .dates import normalize_tx_date
from .schemas import BatchIn, BillCreateIn, TransactionIn


class BatchConflict(Exception):
    """同流水号但原价不一致 —— 整批退回。"""

    def __init__(self, conflicts: list[dict]):
        self.conflicts = conflicts
        details = "; ".join(
            f"流水号 {c['serial_no']} 已存在原价 {c['existing_price']} 分，"
            f"本批为 {c['incoming_price']} 分"
            for c in conflicts
        )
        super().__init__(f"同号异值，整批退回：{details}")


class BillNotFound(Exception):
    pass


@dataclass
class IngestStats:
    batch_id: str
    received: int
    inserted: int
    ignored: int


def ingest_batch(conn: sqlite3.Connection, batch: BatchIn) -> IngestStats:
    """批量录入。

    - 同号同值：忽略（库中已有或同批重复均计为 ignored）；
    - 同号异值：抛出 BatchConflict，整个事务回滚，一条都不落库；
    - 其余新流水在同一个 IMMEDIATE 事务中插入。
    """
    items: list[TransactionIn] = batch.transactions
    batch_id = uuid.uuid4().hex[:16]

    with immediate_transaction(conn):
        serials = [it.serial_no for it in items]
        placeholders = ",".join("?" for _ in serials)
        existing_rows = conn.execute(
            f"SELECT serial_no, original_price FROM transactions "
            f"WHERE serial_no IN ({placeholders})",
            serials,
        ).fetchall()
        existing = {row["serial_no"]: int(row["original_price"]) for row in existing_rows}

        conflicts: list[dict] = []
        first_seen: dict[str, TransactionIn] = {}
        for it in items:
            prev = first_seen.get(it.serial_no)
            if prev is not None:
                # 同批内同号：值不同即冲突；值相同则重复忽略
                if prev.original_price != it.original_price:
                    conflicts.append({
                        "serial_no": it.serial_no,
                        "existing_price": prev.original_price,
                        "incoming_price": it.original_price,
                    })
                continue
            first_seen[it.serial_no] = it
            if it.serial_no in existing and existing[it.serial_no] != it.original_price:
                conflicts.append({
                    "serial_no": it.serial_no,
                    "existing_price": existing[it.serial_no],
                    "incoming_price": it.original_price,
                })

        if conflicts:
            raise BatchConflict(conflicts)

        inserted = 0
        for serial_no, it in first_seen.items():
            if serial_no in existing:
                continue  # 同号同值，忽略旧记录之外的本次录入
            day = normalize_tx_date(it.tx_date)
            conn.execute(
                """
                INSERT INTO transactions
                    (serial_no, card_no, tx_date, day, minute_of_day, operator,
                     original_price, ingest_batch)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (it.serial_no, it.card_no, it.tx_date, day,
                 it.minute_of_day, it.operator, it.original_price, batch_id),
            )
            inserted += 1

    received = len(items)
    return IngestStats(
        batch_id=batch_id,
        received=received,
        inserted=inserted,
        ignored=received - inserted,
    )


def create_bill(conn: sqlite3.Connection, payload: BillCreateIn) -> dict:
    """按自然日开账：一次性确定当日全部已成功录入流水，计算并冻结快照。

    入参日期可能是 ``YYYY-MM-DD`` / ``YYYYMMDD`` / ``YYYY-Www-D`` 任一写法，
    统一归一化为自然日 ``day``；流水表按 ``day`` 取当日**全部写法**的流水
    一起分组清分。账序从该自然日历史最大账序续编，整个过程在一个
    ``BEGIN IMMEDIATE`` 事务内完成，并发开账各自拿到不重复的账序。
    """
    day = normalize_tx_date(payload.tx_date)

    with immediate_transaction(conn):
        rows = conn.execute(
            """
            SELECT serial_no, card_no, tx_date, day, minute_of_day, operator,
                   original_price
            FROM transactions
            WHERE day = ?
            ORDER BY card_no, minute_of_day, serial_no
            """,
            (day,),
        ).fetchall()
        tx_rows = [dict(r) for r in rows]

        if not tx_rows:
            raise ValueError(f"日期 {day} 尚无已成功录入的流水，无法开账")

        # 清分引擎按“每卡每天”成组；三种写法已归一到同一自然日，
        # 传给引擎的 tx_date 统一用归一化日，避免同卡同日被写法拆散。
        for row in tx_rows:
            row["tx_date"] = day

        bill_result = build_bill(tx_rows)

        # 账序按自然日续编（含旧账：旧库迁移后 bills.day 已回填）；
        # IMMEDIATE 事务串行化写操作，并发开账各取一个号，不会撞 UNIQUE(day, seq)
        seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM bills WHERE day = ?",
            (day,),
        ).fetchone()
        seq = int(seq_row["next_seq"])
        bill_no = f"B{day.replace('-', '')}-{seq:03d}"

        conn.execute(
            """
            INSERT INTO bills (bill_no, tx_date, day, seq, tx_count, group_count,
                               total_fare_cents)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (bill_no, day, day, seq, len(tx_rows), len(bill_result.groups),
             bill_result.total_fare_cents),
        )

        op_counts: dict[str, int] = {}
        for item in bill_result.items:
            op_counts[item.operator] = op_counts.get(item.operator, 0) + 1

        for operator, receivable in bill_result.operator_totals.items():
            conn.execute(
                """
                INSERT INTO bill_operators (bill_no, operator, receivable_cents, tx_count)
                VALUES (?, ?, ?, ?)
                """,
                (bill_no, operator, receivable, op_counts[operator]),
            )

        for group in bill_result.groups:
            conn.execute(
                """
                INSERT INTO bill_groups
                    (bill_no, group_seq, card_no, start_minute, end_minute,
                     member_count, group_fare_cents)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (bill_no, group.group_seq, group.card_no, group.start_minute,
                 group.end_minute, group.member_count, group.group_fare_cents),
            )

        for item in bill_result.items:
            conn.execute(
                """
                INSERT INTO bill_items
                    (bill_no, seq, group_seq, serial_no, card_no, tx_date,
                     minute_of_day, operator, original_price, group_fare_cents,
                     base_share_cents, bonus_cents, share_cents, fraction_rank)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (bill_no, item.seq, item.group_seq, item.serial_no, item.card_no,
                 item.tx_date, item.minute_of_day, item.operator,
                 item.original_price, item.group_fare_cents,
                 item.base_share_cents, item.bonus_cents, item.share_cents,
                 item.fraction_rank),
            )

    return get_bill_summary(conn, bill_no)


def _get_bill_row(conn: sqlite3.Connection, bill_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM bills WHERE bill_no = ?", (bill_no,)).fetchone()
    if row is None:
        raise BillNotFound(bill_no)
    return row


def get_bill_summary(conn: sqlite3.Connection, bill_no: str) -> dict:
    bill = _get_bill_row(conn, bill_no)
    op_rows = conn.execute(
        """
        SELECT operator, receivable_cents, tx_count
        FROM bill_operators WHERE bill_no = ?
        ORDER BY receivable_cents DESC, operator ASC
        """,
        (bill_no,),
    ).fetchall()
    return {
        "bill_no": bill["bill_no"],
        "tx_date": bill["tx_date"],
        "seq": bill["seq"],
        "created_at": bill["created_at"],
        "tx_count": bill["tx_count"],
        "group_count": bill["group_count"],
        "total_fare_cents": bill["total_fare_cents"],
        "operator_totals": [dict(r) for r in op_rows],
    }


def list_bills(conn: sqlite3.Connection, tx_date: str | None = None) -> list[dict]:
    if tx_date:
        day = normalize_tx_date(tx_date)  # 非法日期 -> ValueError -> 400
        rows = conn.execute(
            "SELECT * FROM bills WHERE day = ? ORDER BY seq", (day,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM bills ORDER BY day, seq").fetchall()
    return [dict(r) for r in rows]


FIXED_ORDER_DESC = (
    "seq ASC；seq 按 卡号自然序 -> 组首分钟 -> 组内(minute_of_day, 流水号自然序) 固化"
)


def get_item_page(conn: sqlite3.Connection, bill_no: str, page: int,
                  page_size: int) -> dict:
    bill = _get_bill_row(conn, bill_no)
    total = conn.execute(
        "SELECT COUNT(*) AS c FROM bill_items WHERE bill_no = ?", (bill_no,)
    ).fetchone()["c"]
    total_pages = (total + page_size - 1) // page_size if total else 0
    offset = (page - 1) * page_size
    rows = conn.execute(
        """
        SELECT seq, group_seq AS group_no, card_no, serial_no, tx_date,
               minute_of_day, operator, original_price, group_fare_cents,
               base_share_cents, bonus_cents, share_cents, fraction_rank
        FROM bill_items
        WHERE bill_no = ?
        ORDER BY seq ASC
        LIMIT ? OFFSET ?
        """,
        (bill_no, page_size, offset),
    ).fetchall()
    return {
        "bill_no": bill_no,
        "tx_date": bill["tx_date"],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "fixed_order": FIXED_ORDER_DESC,
        "items": [dict(r) for r in rows],
    }


def get_bill_groups(conn: sqlite3.Connection, bill_no: str) -> dict:
    bill = _get_bill_row(conn, bill_no)
    group_rows = conn.execute(
        "SELECT * FROM bill_groups WHERE bill_no = ? ORDER BY group_seq", (bill_no,)
    ).fetchall()
    groups = []
    for g in group_rows:
        item_rows = conn.execute(
            """
            SELECT seq, group_seq AS group_no, card_no, serial_no, tx_date,
                   minute_of_day, operator, original_price, group_fare_cents,
                   base_share_cents, bonus_cents, share_cents, fraction_rank
            FROM bill_items
            WHERE bill_no = ? AND group_seq = ?
            ORDER BY seq ASC
            """,
            (bill_no, g["group_seq"]),
        ).fetchall()
        groups.append({
            "group_no": g["group_seq"],
            "card_no": g["card_no"],
            "start_minute": g["start_minute"],
            "end_minute": g["end_minute"],
            "member_count": g["member_count"],
            "group_fare_cents": g["group_fare_cents"],
            "items": [dict(r) for r in item_rows],
        })
    return {"bill_no": bill_no, "tx_date": bill["tx_date"], "groups": groups}


def list_transactions(conn: sqlite3.Connection, tx_date: str | None,
                      card_no: str | None, page: int, page_size: int) -> dict:
    where: list[str] = []
    params: list = []
    if tx_date:
        # 三种写法指同一天，按归一化自然日查全；非法写法 -> ValueError -> 400
        where.append("day = ?")
        params.append(normalize_tx_date(tx_date))
    if card_no:
        where.append("card_no = ?")
        params.append(card_no)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM transactions {where_sql}", params
    ).fetchone()["c"]
    offset = (page - 1) * page_size
    rows = conn.execute(
        f"""
        SELECT serial_no, card_no, tx_date, day, minute_of_day, operator,
               original_price, ingest_batch, ingested_at
        FROM transactions {where_sql}
        ORDER BY day, minute_of_day, serial_no
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [dict(r) for r in rows],
    }
