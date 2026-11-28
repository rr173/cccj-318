"""商场端路由：签单、本地收款、退款结算、全量核账、客户台账、商户打款。"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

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
from ..reservations import (
    cancel_reservation,
    complete_reservation,
    create_reservation,
    create_sku,
    fix_pick_list,
    get_reservation,
    get_sku,
    list_inventory,
    list_reservations,
    list_skus,
    update_sku,
)
from ..schemas import (
    CustomerLedgerOut,
    CompleteReservationIn,
    FixPickListIn,
    InventoryOut,
    OrderCreateIn,
    OrderOut,
    PaymentIn,
    PayoutCreateIn,
    PayoutOut,
    ReconciliationOut,
    RefundSettleIn,
    RefundOut,
    ReceiptIn,
    ReservationCreateIn,
    ReservationOut,
    StoreAccountOut,
    ItemOut,
    SkuIn,
    SkuOut,
    TransferCreateIn,
    TransferOpIn,
    TransferOut,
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
from ..transfers import (
    cancel_transfer,
    create_transfer,
    get_transfer,
    list_transfers,
    loss_transfer,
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


# ============================================================== 到店提货预约


@router.post("/skus/{sku_id}", response_model=SkuOut, status_code=201)
def create_sku_endpoint(
    sku_id: str, payload: SkuIn, conn: sqlite3.Connection = Depends(get_conn)
) -> SkuOut:
    return create_sku(conn, sku_id, payload)


@router.put("/skus/{sku_id}", response_model=SkuOut)
def update_sku_endpoint(
    sku_id: str, payload: SkuIn, conn: sqlite3.Connection = Depends(get_conn)
) -> SkuOut:
    return update_sku(conn, sku_id, payload)


@router.get("/skus", response_model=list[SkuOut])
def list_skus_endpoint(conn: sqlite3.Connection = Depends(get_conn)) -> list[SkuOut]:
    return list_skus(conn)


@router.get("/skus/{sku_id}", response_model=SkuOut)
def get_sku_endpoint(
    sku_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> SkuOut:
    return get_sku(conn, sku_id)


@router.get("/inventory", response_model=list[InventoryOut])
def list_inventory_endpoint(
    store_id: str | None = None, conn: sqlite3.Connection = Depends(get_conn)
) -> list[InventoryOut]:
    return list_inventory(conn, store_id)


@router.post("/reservations", response_model=ReservationOut, status_code=201)
def create_reservation_endpoint(
    payload: ReservationCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> JSONResponse:
    view, created = create_reservation(conn, payload)
    # 幂等重试返回 200，新建返回 201，便于调用方区分
    return JSONResponse(view.model_dump(), status_code=201 if created else 200)


@router.get("/reservations", response_model=list[ReservationOut])
def list_reservations_endpoint(
    include_finished: bool = False, conn: sqlite3.Connection = Depends(get_conn)
) -> list[ReservationOut]:
    return list_reservations(conn, include_finished)


@router.get("/reservations/{reservation_id}", response_model=ReservationOut)
def get_reservation_endpoint(
    reservation_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> ReservationOut:
    return get_reservation(conn, reservation_id)


@router.post("/reservations/{reservation_id}/fix", response_model=ReservationOut)
def fix_pick_list_endpoint(
    reservation_id: str,
    payload: FixPickListIn | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
) -> ReservationOut:
    return fix_pick_list(conn, reservation_id, payload or FixPickListIn())


@router.post("/reservations/{reservation_id}/cancel", response_model=ReservationOut)
def cancel_reservation_endpoint(
    reservation_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> ReservationOut:
    return cancel_reservation(conn, reservation_id)


@router.post("/reservations/{reservation_id}/complete", response_model=ReservationOut)
def complete_reservation_endpoint(
    reservation_id: str,
    payload: CompleteReservationIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> ReservationOut:
    view, _order_id = complete_reservation(
        conn, reservation_id, payload.paid_cents, payload.order_id
    )
    return view


# ============================================================== 门店间调拨


@router.post("/transfers", response_model=TransferOut, status_code=201)
def create_transfer_endpoint(
    payload: TransferCreateIn, conn: sqlite3.Connection = Depends(get_conn)
) -> JSONResponse:
    view, created = create_transfer(conn, payload)
    # 幂等重试返回 200，新建返回 201，便于调用方区分
    return JSONResponse(view.model_dump(), status_code=201 if created else 200)


@router.get("/transfers", response_model=list[TransferOut])
def list_transfers_endpoint(
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[TransferOut]:
    return list_transfers(conn)


@router.get("/transfers/{transfer_id}", response_model=TransferOut)
def get_transfer_endpoint(
    transfer_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> TransferOut:
    return get_transfer(conn, transfer_id)


@router.post("/transfers/{transfer_id}/cancel", response_model=TransferOut)
def cancel_transfer_endpoint(
    transfer_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> TransferOut:
    return cancel_transfer(conn, transfer_id)


@router.post("/transfers/{transfer_id}/loss", response_model=TransferOut)
def loss_transfer_endpoint(
    transfer_id: str,
    payload: TransferOpIn,
    conn: sqlite3.Connection = Depends(get_conn),
) -> TransferOut:
    # 商场确认仍未交接的在途货已损失（不加回任何库存）
    return loss_transfer(conn, transfer_id, payload)
