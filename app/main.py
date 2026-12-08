"""排印工坊服务（FastAPI）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
然后打开 http://localhost:8000/docs 交互演示。
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from app import service
from app.database import connect, get_db, init_db
from app.seed import DEMO_BATCH_ID
from app.schemas import (
    BatchCreate,
    BatchOut,
    CompleteRequest,
    CompleteResponse,
    DispatchRequest,
    DispatchResponse,
    LooseAdjustRequest,
    LooseOut,
    OkMessage,
    PlanRequest,
    PlanResponse,
)

APP_TITLE = "活字排印工坊 · 排产与还字服务"
APP_DESC = """
面向有限活字的批次排印服务：

* SQLite 保存**散字**（按 `字形 + 字号` 计数）与每批**最多 14 页**的**用字表**、**对样页**关系；
* `GET /api/batches/{id}/plan`：空台（或当前局面）按用字表预计还字，DFS 排出能印完余页的顺序，无解给出中文诊断；
* `POST /api/batches/{id}/dispatch`：**工位空闲 + 所选页打头也能印完余页**才发齐该页用字开排；否则 409 且散字照旧；
* `POST /api/batches/{id}/complete`：报完工，登记本轮可拆各版的**实收字数**；对样两页都印完才同拆还字；
  对样页报完工的**同一请求**可一并点报留版页实收（同拆报工：填了以本次为准、填 0 计零，没填沿用先前登记数）；
  同一页重复上报只入账一次；实报造成余页无解也照收，下次规划按实数试排。

演示种子批次 `demo-qianziwen`（《千字文》10 页，含 P03↔P04、P07↔P08 两对样页）在首次启动时自动写入。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    db_path = os.environ.get("PRINTING_DB") or str(Path(__file__).resolve().parents[1] / "data" / "printing.db")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        init_db(conn)
        seeded = service.seed_demo_if_empty(conn)
        if seeded:
            print(f"[startup] 已写入演示批次 {seeded}，数据库：{db_path}")
    finally:
        conn.close()
    yield


app = FastAPI(
    title=APP_TITLE,
    description=APP_DESC,
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins="*",
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(service.ServiceError)
async def service_error_handler(request: Request, exc: service.ServiceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["meta"], summary="健康检查")
def health(db=Depends(get_db)):
    n = db.execute("SELECT COUNT(*) AS c FROM batches").fetchone()["c"]
    return {"status": "ok", "service": "huozipaiyin", "batches": n}


# ----------------------------- 散字 -----------------------------

@app.get("/api/loose", response_model=LooseOut, tags=["散字"], summary="查看当前散字（按字形+字号）")
def get_loose(db=Depends(get_db)):
    return service.loose_out(db)


@app.post(
    "/api/loose/adjust",
    response_model=LooseOut,
    tags=["散字"],
    summary="补字 / 扣减散字（带账本；演示无解后补字恢复排产）",
)
def adjust_loose(req: LooseAdjustRequest, db=Depends(get_db)):
    return service.adjust_loose(db, req)


# ----------------------------- 批次与页 -----------------------------

@app.get("/api/batches", tags=["批次"], summary="列出批次")
def list_batches(db=Depends(get_db)):
    return {"items": service.list_batches(db)}


@app.post(
    "/api/batches",
    response_model=BatchOut,
    status_code=201,
    tags=["批次"],
    summary="创建批次（每批最多 14 页，可用 pair_code 指定对样页）",
)
def create_batch(req: BatchCreate, db=Depends(get_db)):
    return service.create_batch(db, req)


@app.get("/api/batches/{batch_id}", response_model=BatchOut, tags=["批次"], summary="查看批次、各页状态与用字表")
def get_batch(batch_id: str, db=Depends(get_db)):
    return service.batch_to_dict(db, batch_id)


@app.get(
    "/api/batches/{batch_id}/plan",
    response_model=PlanResponse,
    tags=["排产"],
    summary="求能印完余页的顺序（可带 first_page_id 检查所选页打头）",
)
def get_plan(
    batch_id: str,
    first_page_id: str | None = Query(None, description="强制该页打头"),
    db=Depends(get_db),
):
    return service.build_plan_dict(db, batch_id, first_page_id)


@app.post(
    "/api/batches/{batch_id}/plan",
    response_model=PlanResponse,
    tags=["排产"],
    summary="求顺序 / 检查指定打头页（只读，不改任何数据）",
)
def post_plan(batch_id: str, req: PlanRequest, db=Depends(get_db)):
    return service.build_plan_dict(db, batch_id, req.first_page_id)


@app.post(
    "/api/batches/{batch_id}/dispatch",
    response_model=DispatchResponse,
    tags=["开排"],
    summary="开排闸门：工位空闲且所选页打头可印完余页，才发齐该页用字",
)
def dispatch(batch_id: str, req: DispatchRequest, db=Depends(get_db)):
    return service.dispatch_page(db, batch_id, req.page_id)


@app.post(
    "/api/batches/{batch_id}/complete",
    response_model=CompleteResponse,
    tags=["完工还字"],
    summary="报完工：登记本轮可拆各版实收字数；对样两页可同一请求同拆报工；重复报同一页只入账一次",
)
def complete(batch_id: str, req: CompleteRequest, db=Depends(get_db)):
    return service.complete_reports(db, batch_id, req)


@app.get(
    "/api/batches/{batch_id}/returns",
    tags=["完工还字"],
    summary="各页拆版还字入账记录（每页至多一条）",
)
def list_returns(batch_id: str, db=Depends(get_db)):
    return {"items": service.list_return_records(db, batch_id)}


@app.get(
    "/api/batches/{batch_id}/ledger",
    tags=["核对"],
    summary="散字变动账本（seed/issue/return/adjust）",
)
def list_ledger(batch_id: str, limit: int = Query(200, ge=1, le=1000), db=Depends(get_db)):
    return {"items": service.list_ledger(db, batch_id, limit)}


# ----------------------------- 演示运维 -----------------------------

@app.post(
    "/api/admin/reset-demo",
    tags=["演示运维"],
    summary="清空并重建演示种子（反复演示 / 自测用）",
)
def reset_demo(db=Depends(get_db)):
    return service.reset_demo(db)


@app.get("/api/admin/state", tags=["演示运维"], summary="一次性核对：批次 + 散字 + 入账记录")
def admin_state(db=Depends(get_db)):
    return {
        "batches": service.list_batches(db),
        "loose": service.loose_out(db),
        "demo_returns": service.list_return_records(db, DEMO_BATCH_ID),
        "ledger_tail": service.list_ledger(db, None, 30),
    }
