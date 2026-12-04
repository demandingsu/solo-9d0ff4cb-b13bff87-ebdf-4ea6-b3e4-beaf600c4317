"""请求/响应 Pydantic 模型（金额一律为整数分）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic import AliasChoices

from .dates import SUPPORTED_DATE_DESC, normalize_tx_date


def _validate_iso_date(value: str) -> str:
    """归一化日期写法（YYYY-MM-DD / YYYYMMDD / YYYY-Www-D）并校验合法性。"""
    try:
        return normalize_tx_date(value)
    except ValueError as exc:
        raise ValueError(f"日期必须是 {SUPPORTED_DATE_DESC} 且为合法日期：{exc}") from exc


def _coerce_scalar_str(value):
    """容忍 JSON 中流水号/卡号/运营方以数字形式给出。"""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    return value


class TransactionIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    serial_no: str = Field(min_length=1, max_length=64, description="流水号（同号同值幂等）")
    card_no: str = Field(min_length=1, max_length=64, description="卡号")
    tx_date: str = Field(
        min_length=8,
        max_length=10,
        description=f"上报原始日期写法，支持 {SUPPORTED_DATE_DESC}",
    )
    minute_of_day: int = Field(ge=0, le=1439, description="当天分钟数 0..1439；也接受 HH:MM")
    operator: str = Field(min_length=1, max_length=64, description="运营方名称")
    original_price: int = Field(gt=0, le=100_000_000, description="原价，正整数分")

    @field_validator("serial_no", "card_no", "operator", mode="before")
    @classmethod
    def _coerce_str_fields(cls, value):
        return _coerce_scalar_str(value)

    @field_validator("tx_date", mode="before")
    @classmethod
    def _check_date(cls, value: str) -> str:
        """先归一化校验合法性；通过后原样保留上报写法（归一化在入库时另存 day 列）。"""
        if not isinstance(value, str):
            raise ValueError(f"日期必须是字符串，支持 {SUPPORTED_DATE_DESC}")
        normalize_tx_date(value)  # 仅做合法性校验，抛 ValueError -> 422
        return value.strip()

    @field_validator("minute_of_day", mode="before")
    @classmethod
    def _parse_minute(cls, value):
        if isinstance(value, str):
            text = value.strip()
            if ":" in text:
                hour, minute = text.split(":", 1)
                return int(hour) * 60 + int(minute)
            return int(text)
        return value


class BatchIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # 主字段 transactions；同时兼容常见别名 items / flows
    transactions: list[TransactionIn] = Field(
        min_length=1,
        max_length=5000,
        validation_alias=AliasChoices("transactions", "items", "flows"),
        description="本批刷卡流水（至少 1 笔，至多 5000 笔）",
    )


class BatchResult(BaseModel):
    batch_id: str
    received: int
    inserted: int
    ignored: int
    message: str


class ConflictDetail(BaseModel):
    serial_no: str
    existing_price: int
    incoming_price: int


class BatchConflictError(BaseModel):
    error: Literal["batch_conflict"] = "batch_conflict"
    message: str
    conflicts: list[ConflictDetail]


class BillCreateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tx_date: str = Field(
        min_length=8,
        max_length=10,
        validation_alias=AliasChoices("tx_date", "date"),
        description=f"开账日期，支持 {SUPPORTED_DATE_DESC}；按自然日归一化处理",
    )

    @field_validator("tx_date")
    @classmethod
    def _check_date(cls, value: str) -> str:
        # 开账入口直接归一化：三种写法指同一天时，开的是同一张自然日账
        return _validate_iso_date(value)


class OperatorTotal(BaseModel):
    operator: str
    receivable_cents: int
    tx_count: int


class BillSummary(BaseModel):
    bill_no: str
    tx_date: str
    seq: int
    created_at: str
    tx_count: int
    group_count: int
    total_fare_cents: int
    operator_totals: list[OperatorTotal]


class BillListItem(BaseModel):
    bill_no: str
    tx_date: str
    seq: int
    created_at: str
    tx_count: int
    group_count: int
    total_fare_cents: int


class BillItemOut(BaseModel):
    seq: int
    group_no: int
    card_no: str
    serial_no: str
    tx_date: str
    minute_of_day: int
    operator: str
    original_price: int
    group_fare_cents: int
    base_share_cents: int
    bonus_cents: int
    share_cents: int
    fraction_rank: int


class ItemPage(BaseModel):
    bill_no: str
    tx_date: str
    page: int
    page_size: int
    total: int
    total_pages: int
    fixed_order: str
    items: list[BillItemOut]


class GroupOut(BaseModel):
    group_no: int
    card_no: str
    start_minute: int
    end_minute: int
    member_count: int
    group_fare_cents: int
    items: list[BillItemOut]


class BillGroupsOut(BaseModel):
    bill_no: str
    tx_date: str
    groups: list[GroupOut]


class TransactionOut(BaseModel):
    serial_no: str
    card_no: str
    tx_date: str
    day: str
    minute_of_day: int
    operator: str
    original_price: int
    ingest_batch: str | None = None
    ingested_at: str | None = None


class TransactionPage(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[TransactionOut]


class HealthOut(BaseModel):
    status: str
    service: str
    db_path: str
