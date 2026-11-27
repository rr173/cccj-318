"""鉴权依赖。

- 商场端（mall）：持商场管理密钥，可签单、录收款、发起退款结算、看全量核账；
- 门店端（store）：持本店 api_key，只能验收本店退件、查看本店商品明细，
  看不到也不能操作其他门店的数据。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from fastapi import Depends, Header

from .db import DEFAULT_MALL_KEY, get_conn
from .errors import AuthError, NotFoundError

MALL_HEADER = "X-Mall-Key"
STORE_HEADER = "X-Store-Key"


@dataclass
class StorePrincipal:
    store_id: str
    store_name: str


def require_mall(x_mall_key: str | None = Header(default=None, alias=MALL_HEADER)) -> None:
    if x_mall_key is None or x_mall_key != DEFAULT_MALL_KEY:
        raise AuthError("商场管理密钥无效")


def require_store(
    x_store_key: str | None = Header(default=None, alias=STORE_HEADER),
    conn: sqlite3.Connection = Depends(get_conn),
) -> StorePrincipal:
    if not x_store_key:
        raise AuthError("缺少门店密钥")
    row = conn.execute(
        "SELECT store_id, store_name FROM stores WHERE api_key = ?", (x_store_key,)
    ).fetchone()
    if row is None:
        raise AuthError("门店密钥无效")
    return StorePrincipal(store_id=row["store_id"], store_name=row["store_name"])


def load_store_or_404(conn: sqlite3.Connection, store_id: str) -> None:
    row = conn.execute("SELECT 1 FROM stores WHERE store_id = ?", (store_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"门店不存在: {store_id}")
