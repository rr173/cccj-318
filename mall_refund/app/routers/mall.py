"""商场端路由：签单、本地收款、退款结算、全量核账、客户台账、商户打款。"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from ..db import get_conn
from ..payouts import (
    cancel_payout,
    create_payout,
    get_payout,
    list_payouts,
    list_store_accounts,
    record_receipt,
    send_payout,
)
from ..schemas import (
    CustomerLedgerOut,
    OrderCreateIn,
    OrderOut,
    PaymentIn,
    PayoutCreateIn,
    PayoutOut,
    ReconciliationOut,
    RefundSettleIn,
    RefundOut,
    ReceiptIn,
    StoreAccountOut,
    ItemOut,
)
from ..security import require_mall
from ..services import (
    _list_items,
    create_order,
    get_customer_ledger,
    get_reconciliation,
    record_payment,
    settle_refund,
)

router = APIRouter(prefix="/mall", tags=["mall"], dependencies=[Depends(require_mall)])


def _order_out(conn: sqlite3.Connection, order_id: str) -> OrderOut:
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    items = _list_items(conn, order_id)
    return OrderOut(
        order_id=order["order_id"],
        threshold_cents=order["threshold_cents"],
        discount_cents=order["discount_cents"],
        original_total=order["original_total"],
        payable_cents=order["payable_cents"],
        paid_cents=order["paid_cents"],
        items=[ItemOut(**dict(it)) for it in items],
    )


@router.post("/orders", response_model=OrderOut, status_code=201)
def create_order_endpoint(
    payload: OrderCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> OrderOut:
    create_order(conn, payload)
    return _order_out(conn, payload.order_id)


@router.post("/orders/{order_id}/payment", response_model=OrderOut)
def payment_endpoint(
    order_id: str,
    payload: PaymentIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> OrderOut:
    record_payment(conn, order_id, payload.paid_cents)
    return _order_out(conn, order_id)


@router.post("/orders/{order_id}/refunds", response_model=RefundOut, status_code=201)
def refund_endpoint(
    order_id: str,
    payload: RefundSettleIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> RefundOut:
    return settle_refund(conn, order_id, payload.item_ids)


@router.get("/orders/{order_id}/reconciliation", response_model=ReconciliationOut)
def reconciliation_endpoint(
    order_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    return get_reconciliation(conn, order_id)


@router.get("/orders/{order_id}/customer-ledger", response_model=CustomerLedgerOut)
def customer_ledger_endpoint(
    order_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> dict:
    return get_customer_ledger(conn, order_id)


# ---------------------------------------------------------------- 商户打款


@router.post("/payouts", response_model=PayoutOut, status_code=201)
def create_payout_endpoint(
    payload: PayoutCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> PayoutOut:
    return create_payout(conn, payload)


@router.get("/payouts", response_model=list[PayoutOut])
def list_payouts_endpoint(conn: sqlite3.Connection = Depends(get_conn)) -> list[PayoutOut]:
    return list_payouts(conn)


@router.get("/payouts/{payout_id}", response_model=PayoutOut)
def get_payout_endpoint(
    payout_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> PayoutOut:
    return get_payout(conn, payout_id)


@router.post("/payouts/{payout_id}/cancel", response_model=PayoutOut)
def cancel_payout_endpoint(
    payout_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> PayoutOut:
    return cancel_payout(conn, payout_id)


@router.post("/payouts/{payout_id}/send", response_model=PayoutOut)
def send_payout_endpoint(
    payout_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> PayoutOut:
    return send_payout(conn, payout_id)


@router.post(
    "/payouts/{payout_id}/instructions/{instruction_id}/receipt",
    response_model=PayoutOut,
)
def receipt_endpoint(
    payout_id: str,
    instruction_id: int,
    payload: ReceiptIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> PayoutOut:
    return record_receipt(
        conn, payout_id, instruction_id, payload.result, payload.amount_cents
    )


@router.get("/stores/accounts", response_model=list[StoreAccountOut])
def store_accounts_endpoint(conn: sqlite3.Connection = Depends(get_conn)) -> list[StoreAccountOut]:
    store_ids = [
        r["store_id"] for r in conn.execute("SELECT store_id FROM stores ORDER BY store_id")
    ]
    return list_store_accounts(conn, store_ids)


@router.get("/stores/{store_id}/account", response_model=StoreAccountOut)
def store_account_endpoint(
    store_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> StoreAccountOut:
    return list_store_accounts(conn, [store_id])[0]
