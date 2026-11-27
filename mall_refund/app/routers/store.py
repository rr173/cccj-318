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
from ..schemas import ConfirmationOut, ItemOut, StoreAccountOut, StorePayoutLineOut
from ..security import StorePrincipal, require_store
from ..services import confirm_return, list_store_items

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
