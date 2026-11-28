"""门店端路由：只能查看本店商品、验收本店退件、查看本店打款与额度。

本店不能替另一店验收，也不能读取另一店的商品明细或打款行：
所有查询/操作都在 SQL 与服务层强制 store_id 过滤，
对他店商品/打款单统一表现为 404，不泄露存在性。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import get_conn
from ..payouts import (
    get_store_payout_line,
    list_store_payout_lines,
    store_account,
)
from ..reservations import (
    get_inventory_basis,
    list_store_reservation_items,
    mark_item_ready,
    report_inventory,
)
from ..schemas import (
    ConfirmationOut,
    InventoryBasisOut,
    InventoryOut,
    InventoryReportIn,
    ItemOut,
    StoreAccountOut,
    StorePayoutLineOut,
    StoreReservationItemOut,
    TransferOpIn,
    TransferOut,
)
from ..security import StorePrincipal, require_store
from ..services import confirm_return, list_store_items
from ..transfers import (
    get_store_transfer,
    list_store_transfers,
    receive_transfer,
    return_transfer,
    ship_transfer,
)

router = APIRouter(prefix="/store", tags=["store"])


@router.get("/items", response_model=list[ItemOut])
def list_items_endpoint(
    order_id: str | None = None,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[ItemOut]:
    rows = list_store_items(conn, store.store_id, order_id)
    return [ItemOut(**dict(r)) for r in rows]


@router.post(
    "/items/{item_id}/confirm", response_model=ConfirmationOut, status_code=201
)
def confirm_endpoint(
    item_id: str,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> ConfirmationOut:
    row = confirm_return(conn, store.store_id, item_id)
    return ConfirmationOut(**dict(row))


# ---------------------------------------------------------------- 打款与额度


@router.get("/account", response_model=StoreAccountOut)
def account_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> StoreAccountOut:
    return store_account(conn, store.store_id)


@router.get("/payouts", response_model=list[StorePayoutLineOut])
def list_payouts_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[StorePayoutLineOut]:
    return list_store_payout_lines(conn, store.store_id)


@router.get("/payouts/{payout_id}", response_model=StorePayoutLineOut)
def get_payout_endpoint(
    payout_id: str,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> StorePayoutLineOut:
    return get_store_payout_line(conn, store.store_id, payout_id)


# ============================================================== 报量与提货预约


@router.put("/inventory", response_model=list[InventoryOut])
def report_inventory_endpoint(
    payload: InventoryReportIn,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[InventoryOut]:
    # 门店以本店身份全量上报本店各 SKU 未售实物总数
    # （含已留待发的调拨货，不含在途货）；可随盘点结果提交报量依据
    return report_inventory(conn, store.store_id, payload.lines, payload.basis)


@router.get("/inventory/basis", response_model=InventoryBasisOut)
def inventory_basis_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> InventoryBasisOut:
    # 取得本店各 SKU 的报量依据（版本戳 + 未售总数），随盘点结果提交
    return get_inventory_basis(conn, store.store_id)


@router.get("/inventory", response_model=list[InventoryOut])
def list_inventory_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[InventoryOut]:
    from ..reservations import list_inventory

    return list_inventory(conn, store.store_id)


@router.get("/reservations", response_model=list[StoreReservationItemOut])
def list_reservations_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[StoreReservationItemOut]:
    # 只能看到本店被分到的单位，他店备货明细不可见
    return list_store_reservation_items(conn, store.store_id)


@router.post(
    "/reservations/{reservation_id}/items/{line_no}/ready",
    response_model=StoreReservationItemOut,
)
def mark_ready_endpoint(
    reservation_id: str,
    line_no: int,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> StoreReservationItemOut:
    return mark_item_ready(conn, store.store_id, reservation_id, line_no)


# ============================================================== 门店间调拨


@router.get("/transfers", response_model=list[TransferOut])
def list_transfers_endpoint(
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> list[TransferOut]:
    # 只列本店作为发货店或收货店的调拨单
    return list_store_transfers(conn, store.store_id)


@router.get("/transfers/{transfer_id}", response_model=TransferOut)
def get_transfer_endpoint(
    transfer_id: str,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> TransferOut:
    # 非当事门店统一 404，不泄露存在性
    return get_store_transfer(conn, store.store_id, transfer_id)


@router.post("/transfers/{transfer_id}/ship", response_model=TransferOut)
def ship_transfer_endpoint(
    transfer_id: str,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> TransferOut:
    # 发货店确认整单发出（重复调用幂等，不重复扣库存）
    return ship_transfer(conn, store.store_id, transfer_id)


@router.post("/transfers/{transfer_id}/receive", response_model=TransferOut)
def receive_transfer_endpoint(
    transfer_id: str,
    payload: TransferOpIn,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> TransferOut:
    # 收货店分批确认收到：收货店未售库存增加
    return receive_transfer(conn, store.store_id, transfer_id, payload)


@router.post("/transfers/{transfer_id}/return", response_model=TransferOut)
def return_transfer_endpoint(
    transfer_id: str,
    payload: TransferOpIn,
    store: StorePrincipal = Depends(require_store),
    conn=Depends(get_conn),
) -> TransferOut:
    # 发货店确认实际退回：发货店未售库存增加
    return return_transfer(conn, store.store_id, transfer_id, payload)
