"""客户公开路由：凭订单号查询本单实际退款与待补款（无门店明细）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import get_conn
from ..schemas import CustomerLedgerOut
from ..services import get_customer_ledger

router = APIRouter(prefix="/customer", tags=["customer"])


@router.get("/orders/{order_id}/ledger", response_model=CustomerLedgerOut)
def ledger_endpoint(order_id: str, conn=Depends(get_conn)) -> dict:
    return get_customer_ledger(conn, order_id)
