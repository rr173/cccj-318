"""FastAPI 应用入口。

启动：
    uvicorn app.main:app --reload
默认演示密钥（可用环境变量覆盖）：
    MALL_ADMIN_KEY   商场管理密钥（默认 mall-admin-key）
    MALL_REFUND_DB   SQLite 文件路径
门店密钥见 app/db.py SEED_STORES（store-S01-key / store-S02-key）。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .db import init_db
from .errors import BusinessError
from .routers import customer, mall, store

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .db import init_db
from .errors import BusinessError
from .routers import customer, mall, store


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="商场联营订单退款核账后端",
    version="1.0.0",
    description="多店联营订单的签单冻结、门店验收、退款结算与核账（金额单位：分）",
    lifespan=lifespan,
)


@app.exception_handler(BusinessError)
async def business_error_handler(_: Request, exc: BusinessError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}},
    )


@app.get("/health", tags=["system"])
def health() -> dict:
    return {"status": "ok"}


app.include_router(mall.router)
app.include_router(store.router)
app.include_router(customer.router)
