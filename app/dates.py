"""日期写法归一化。

车载机上报同一自然日时可能使用三种写法：

- ``2026-12-03``（ISO 日历日期，YYYY-MM-DD）
- ``20261203``（紧凑写法，YYYYMMDD）
- ``2026-W49-4``（ISO 周日历日期，YYYY-Www-D）

本模块把三种写法（以及历史上可能落库的其他 ISO 写法）统一换算成
``YYYY-MM-DD`` 日历日期串，作为清分、开账与按日查询的“自然日”口径。
原报文字符串仍保留在流水记录的 ``tx_date`` 字段中，不抹除原始写法。
"""

from __future__ import annotations

import re
from datetime import date

# 20261203：8 位纯数字
_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
# 2026-W49-4：ISO 周日历，周年 4 位、周号 2 位、星期 1 位（周一=1 … 周日=7）
_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})-([1-7])$")

SUPPORTED_DATE_DESC = "YYYY-MM-DD、YYYYMMDD 或 YYYY-Www-D（如 2026-12-03、20261203、2026-W49-4）"


def normalize_tx_date(value) -> str:
    """把受支持的日期写法归一化为 ``YYYY-MM-DD``。

    非法日期（含格式不支持、月日越界、周号越界等）抛 :class:`ValueError`，
    由上层统一转成 400/422 响应，绝不静默当成另一天。
    """
    if not isinstance(value, str):
        raise ValueError(f"日期必须是字符串，支持 {SUPPORTED_DATE_DESC}")
    text = value.strip()
    if not text:
        raise ValueError(f"日期不能为空，支持 {SUPPORTED_DATE_DESC}")

    compact = _COMPACT_RE.match(text)
    if compact:
        year, month, day = (int(part) for part in compact.groups())
        try:
            return date(year, month, day).isoformat()
        except ValueError as exc:
            raise ValueError(f"日期 {value} 不是合法日历日期：{exc}") from exc

    week = _WEEK_RE.match(text)
    if week:
        iso_year, week_no, weekday = (int(part) for part in week.groups())
        try:
            return date.fromisocalendar(iso_year, week_no, weekday).isoformat()
        except ValueError as exc:
            raise ValueError(f"日期 {value} 不是合法 ISO 周日期：{exc}") from exc

    # 兜底：标准 ISO 日历日期（YYYY-MM-DD）及 Python 能识别的其他 ISO 写法
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError(
            f"日期 {value} 格式不支持，支持 {SUPPORTED_DATE_DESC}"
        ) from exc
