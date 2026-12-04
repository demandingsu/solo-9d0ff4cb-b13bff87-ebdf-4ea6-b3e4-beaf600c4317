"""FastAPI 应用：批量录入、按日开账、账单分页明细。

启动（本地）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（容器）：
    docker compose up -d --build
交互试算：
    浏览器打开 http://127.0.0.1:8000/docs
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import services
from .config import SERVICE_NAME, db_path
from .database import get_db, init_db
from .schemas import (
    BatchConflictError,
    BatchIn,
    BatchResult,
    BillCreateIn,
    BillGroupsOut,
    BillListItem,
    BillSummary,
    HealthOut,
    ItemPage,
    TransactionPage,
)

logger = logging.getLogger("clearing")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("清分服务已启动，SQLite: %s", db_path())
    yield


app = FastAPI(
    title="公交联运清分服务",
    version="1.0.0",
    description=(
        "公交联运试点票款清分：\n\n"
        "- 批量录入刷卡流水（流水号/卡号/日期/当天分钟/运营方/原价分）；\n"
        "- 日期支持 YYYY-MM-DD、YYYYMMDD、YYYY-Www-D 三种写法，按自然日归一化，"
        "同一自然日的混写法流水一起分组清分、按日查全；\n"
        "- 同号同值忽略，同号异值整批退回；\n"
        "- 每卡每天按分钟、流水号排序，组首锚定不足 60 分钟成组；\n"
        "- 组票款取最高原价，按原价比例向下取整到分，余分按小数余数"
        "降序每笔补 1 分、平局按流水号；\n"
        "- 按日期开账并冻结所用流水，返回账单号与各运营方应收合计；\n"
        "- 凭账单号按固定顺序分页取各笔所属组及分款；补传后可另开新账，"
        "旧账快照与分页始终不变，SQLite 持久化支持重启原样取全。"
    ),
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# 统一错误处理
# ---------------------------------------------------------------------------


@app.exception_handler(services.BatchConflict)
async def batch_conflict_handler(request: Request, exc: services.BatchConflict):
    body = BatchConflictError(message=str(exc), conflicts=exc.conflicts)
    return JSONResponse(status_code=409, content=body.model_dump())


@app.exception_handler(services.BillNotFound)
async def bill_not_found_handler(request: Request, exc: services.BillNotFound):
    return JSONResponse(
        status_code=404,
        content={"error": "bill_not_found", "message": f"账单不存在：{exc}"},
    )


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    return JSONResponse(
        status_code=400, content={"error": "bad_request", "message": str(exc)}
    )


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------


@app.get("/", tags=["基础"], summary="服务信息")
def root():
    return {
        "service": SERVICE_NAME,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/api/health",
    }


@app.get("/api/health", tags=["基础"], response_model=HealthOut, summary="健康检查")
def health():
    return HealthOut(status="ok", service=SERVICE_NAME, db_path=str(db_path()))


# ---------------------------------------------------------------------------
# 流水批量录入与查询
# ---------------------------------------------------------------------------


@app.post(
    "/api/transactions/batch",
    tags=["流水录入"],
    response_model=BatchResult,
    summary="批量录入刷卡流水（同号同值忽略，异值整批退回）",
)
@app.post(
    "/api/transactions",
    tags=["流水录入"],
    response_model=BatchResult,
    summary="批量录入刷卡流水（/api/transactions/batch 的同体别名）",
)
@app.post("/api/ingest/batch", tags=["流水录入"], response_model=BatchResult,
          include_in_schema=False)
def post_batch(batch: BatchIn, conn=Depends(get_db)):
    stats = services.ingest_batch(conn, batch)
    logger.info(
        "批次 %s 录入完成：received=%s inserted=%s ignored=%s",
        stats.batch_id, stats.received, stats.inserted, stats.ignored,
    )
    message = (
        f"共收到 {stats.received} 笔，新录入 {stats.inserted} 笔，"
        f"同号同值忽略 {stats.ignored} 笔"
    )
    return BatchResult(
        batch_id=stats.batch_id,
        received=stats.received,
        inserted=stats.inserted,
        ignored=stats.ignored,
        message=message,
    )


@app.get(
    "/api/transactions",
    tags=["流水查询"],
    response_model=TransactionPage,
    summary="查询已成功录入的原始流水（可按日期/卡号过滤）",
)
def get_transactions(
    tx_date: str | None = Query(
        default=None,
        description="按自然日过滤，支持 YYYY-MM-DD、YYYYMMDD、YYYY-Www-D，三种写法查同一天",
    ),
    card_no: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    conn=Depends(get_db),
):
    return services.list_transactions(conn, tx_date, card_no, page, page_size)


# ---------------------------------------------------------------------------
# 开账与账单
# ---------------------------------------------------------------------------


@app.post(
    "/api/bills",
    tags=["清分开账"],
    response_model=BillSummary,
    status_code=201,
    summary="按日期开账：冻结当日全部已录入流水并完成清分",
)
def post_bill(payload: BillCreateIn, conn=Depends(get_db)):
    summary = services.create_bill(conn, payload)
    logger.info(
        "开账 %s（日期 %s，流水 %s 笔，组 %s 个，票款合计 %s 分）",
        summary["bill_no"], summary["tx_date"], summary["tx_count"],
        summary["group_count"], summary["total_fare_cents"],
    )
    return summary


@app.get(
    "/api/bills",
    tags=["清分开账"],
    response_model=list[BillListItem],
    summary="列出账单（可按日期过滤，按账序号升序）",
)
def get_bills(
    tx_date: str | None = Query(
        default=None,
        description="按自然日过滤，支持 YYYY-MM-DD、YYYYMMDD、YYYY-Www-D",
    ),
    conn=Depends(get_db),
):
    return services.list_bills(conn, tx_date)


@app.get(
    "/api/bills/{bill_no}",
    tags=["账单明细"],
    response_model=BillSummary,
    summary="账单汇总：账单号与各运营方应收合计",
)
def get_bill(bill_no: str, conn=Depends(get_db)):
    return services.get_bill_summary(conn, bill_no)


@app.get(
    "/api/bills/{bill_no}/items",
    tags=["账单明细"],
    response_model=ItemPage,
    summary="按固定顺序分页取各笔所属组及分款",
)
@app.get(
    "/api/bills/{bill_no}/details",
    tags=["账单明细"],
    response_model=ItemPage,
    include_in_schema=False,
)
def get_bill_items(
    bill_no: str,
    page: int = Query(default=1, ge=1, description="页码，从 1 开始"),
    page_size: int = Query(default=50, ge=1, le=500, description="每页笔数"),
    conn=Depends(get_db),
):
    return services.get_item_page(conn, bill_no, page, page_size)


@app.get(
    "/api/bills/{bill_no}/groups",
    tags=["账单明细"],
    response_model=BillGroupsOut,
    summary="按组返回账单全部分组与组内各笔分款",
)
def get_bill_groups(bill_no: str, conn=Depends(get_db)):
    return services.get_bill_groups(conn, bill_no)
