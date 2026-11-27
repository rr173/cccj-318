"""门店端路由：只能查看本店商品、验收本店退件。

本店不能替另一店验收，也不能读取另一店的商品明细：
所有查询/操作都在 SQL 与服务层强制 store_id 过滤，
对他店商品统一表现为 404，不泄露存在性。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import get_conn
from ..schemas import ConfirmationOut, ItemOut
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
