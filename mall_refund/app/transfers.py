"""门店间调拨：开单留货、撤销、发出、分批交接（收到/退回/损失）与结清。

定位
====

调拨**不是销售**：不产生订单、退款或商户结算，只移动实物库存的归属。
不接物流系统：两店各自确认经手的实物（发货店确认发出/退回，收货店确认
收到），商场确认损失。

状态机
======

::

    调拨单: open ──商场撤销──────────────> cancelled（留货立即释放）
            open ──发货店确认整单发出────> shipped（发货店未售总数整单扣除）
            shipped ──分批 收到/退回/损失──> shipped（仍有在途）
            shipped ──整单各件去向全明确──> settled（结清）

库存与承诺模型
==============

- **留货（open）**：实物仍计在发货店未售总数 ``unsold_count`` 里，但作为
  硬占用从预约可行性容量中扣除（见 ``reservations._build_feasibility``），
  不能再承诺给提货预约；已固定清单不变，未固定件照常参与全局匹配改配。
- **发出（shipped）**：整单从发货店 ``unsold_count`` 扣除，全部在途；
  在途货不计入任何门店库存，收货店此时还不能拿它预约。
- **交接**：收货店确认收到 → 收货店库存增加；发货店确认退回 → 发货店
  库存增加；商场确认损失 → 不加回任何库存。每次操作指明 SKU 与件数，
  只能处理在途货；一件只能有一种最终去向
  （``received + returned + lost <= quantity`` 由 CHECK 与条件 UPDATE 双重保证）。
- **报量语义**：门店报量继续报本店未售实物总数——含已留待发的货，
  不含在途货；报量只是盘点申报，不能代替任何交接确认。

幂等
====

- 同一调拨单号同内容重试幂等（不重复留货），异内容 409；
  已撤销/已结清的单号不复活（一律 409）。
- 发出/撤销是整单动作，以单号天然幂等：重复调用返回当前状态，不重复扣减。
- 交接操作以单内操作号 ``op_id`` 幂等：同号同内容重试不重复影响库存与
  交接结果（即使该操作曾使整单结清，重试仍幂等返回）；同号异内容 409。

并发与持久化
============

所有写操作在单个 ``BEGIN IMMEDIATE`` 事务内完成，SQLite 单写者锁把并发的
调拨、报量与预约串行化为某个实际先后顺序；发出在同一事务内扣库存 + 改单
状态，交接在同一事务内加库存 + 记去向，重启后不会出现单据与实物库存各
更新一半的状态。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from .errors import BusinessError, ConflictError, NotFoundError
from .reservations import (
    _check_global_feasibility,
    now_text,
    sweep_expired,
)
from .schemas import (
    TransferCreateIn,
    TransferLineOut,
    TransferOpIn,
    TransferOut,
)

# 调拨单状态
T_OPEN = "open"
T_SHIPPED = "shipped"
T_CANCELLED = "cancelled"
T_SETTLED = "settled"

# 交接操作类型
OP_RECEIVE = "receive"   # 收货店确认收到 → 收货店库存增加
OP_RETURN = "return"     # 发货店确认退回 → 发货店库存增加
OP_LOSS = "loss"         # 商场确认损失 → 不加回任何库存


# ---------------------------------------------------------------- 基础读取


def _get_transfer(conn: sqlite3.Connection, transfer_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM transfers WHERE transfer_id = ?", (transfer_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"调拨单不存在: {transfer_id}")
    return row


def _list_transfer_lines(
    conn: sqlite3.Connection, transfer_id: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM transfer_lines WHERE transfer_id = ? ORDER BY sku_id",
        (transfer_id,),
    ).fetchall()


def _transfer_out(conn: sqlite3.Connection, row: sqlite3.Row) -> TransferOut:
    lines = _list_transfer_lines(conn, row["transfer_id"])
    out_lines: list[TransferLineOut] = []
    for line in lines:
        resolved = line["received"] + line["returned"] + line["lost"]
        if row["status"] == T_OPEN:
            # 已开单未发出：全部件仍留在发货店待发
            pending, in_transit = line["quantity"], 0
        elif row["status"] == T_SHIPPED:
            # 已发出：未交接部分在途
            pending, in_transit = 0, line["quantity"] - resolved
        else:
            # 已撤销（从未发出）/ 已结清（去向全部明确）：无待发无在途
            pending, in_transit = 0, 0
        out_lines.append(
            TransferLineOut(
                sku_id=line["sku_id"],
                ordered=line["quantity"],
                pending=pending,
                in_transit=in_transit,
                received=line["received"],
                returned=line["returned"],
                lost=line["lost"],
            )
        )
    return TransferOut(
        transfer_id=row["transfer_id"],
        status=row["status"],
        from_store=row["from_store"],
        to_store=row["to_store"],
        created_at=row["created_at"],
        shipped_at=row["shipped_at"],
        cancelled_at=row["cancelled_at"],
        settled_at=row["settled_at"],
        lines=out_lines,
    )


def get_transfer(conn: sqlite3.Connection, transfer_id: str) -> TransferOut:
    return _transfer_out(conn, _get_transfer(conn, transfer_id))


def list_transfers(conn: sqlite3.Connection) -> list[TransferOut]:
    rows = conn.execute("SELECT * FROM transfers ORDER BY rowid").fetchall()
    return [_transfer_out(conn, r) for r in rows]


def get_store_transfer(
    conn: sqlite3.Connection, store_id: str, transfer_id: str
) -> TransferOut:
    """门店视角：只有两家当事门店能看到这张单，其他门店统一 404。"""
    row = _get_transfer(conn, transfer_id)
    if store_id not in (row["from_store"], row["to_store"]):
        raise NotFoundError(f"本店不存在该调拨单: {transfer_id}")
    return _transfer_out(conn, row)


def list_store_transfers(
    conn: sqlite3.Connection, store_id: str
) -> list[TransferOut]:
    """本店作为发货店或收货店的全部调拨单（不含任何他店库存信息）。"""
    rows = conn.execute(
        "SELECT * FROM transfers WHERE from_store = ? OR to_store = ? ORDER BY rowid",
        (store_id, store_id),
    ).fetchall()
    return [_transfer_out(conn, r) for r in rows]


# ---------------------------------------------------------------- 指纹


def _transfer_fingerprint(payload: TransferCreateIn) -> str:
    canonical = json.dumps(
        {
            "from_store": payload.from_store,
            "to_store": payload.to_store,
            "lines": sorted([line.sku_id, line.quantity] for line in payload.lines),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _op_fingerprint(op_type: str, payload: TransferOpIn) -> str:
    canonical = json.dumps(
        {
            "op_type": op_type,
            "lines": sorted([line.sku_id, line.quantity] for line in payload.lines),
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 开单


def create_transfer(
    conn: sqlite3.Connection, payload: TransferCreateIn
) -> tuple[TransferOut, bool]:
    """商场开调拨单，为整单留货。返回 (调拨单视图, 是否新建)。

    留货仍计在发货店未售总数里，但从预约可行性容量中扣除；
    开单后全部有效预约仍须能同时兑现（未固定件可改配，固定清单不变），
    否则整单拒绝、不落库。同号同内容重试幂等；同号异内容 409；
    已撤销/已结清的单号不复活。
    """
    fingerprint = _transfer_fingerprint(payload)
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        existing = conn.execute(
            "SELECT * FROM transfers WHERE transfer_id = ?", (payload.transfer_id,)
        ).fetchone()
        if existing is not None:
            if existing["status"] in (T_CANCELLED, T_SETTLED):
                raise ConflictError(
                    "transfer_finished",
                    "该调拨单号对应的调拨单已结束（撤销/结清），不能复用或复活",
                )
            if existing["fingerprint"] != fingerprint:
                raise ConflictError(
                    "transfer_content_conflict",
                    "同一调拨单号已存在且开单内容不同，拒绝覆盖",
                )
            conn.commit()
            return get_transfer(conn, payload.transfer_id), False

        for store_id in (payload.from_store, payload.to_store):
            if conn.execute(
                "SELECT 1 FROM stores WHERE store_id = ?", (store_id,)
            ).fetchone() is None:
                raise NotFoundError(f"门店不存在: {store_id}")

        sku_ids = [line.sku_id for line in payload.lines]
        found = {
            r["sku_id"]
            for r in conn.execute(
                f"SELECT sku_id FROM skus WHERE sku_id IN "
                f"({','.join('?' for _ in sku_ids)})",
                sku_ids,
            ).fetchall()
        }
        missing = sorted(set(sku_ids) - found)
        if missing:
            raise NotFoundError(f"SKU 不存在: {missing}")

        conn.execute(
            "INSERT INTO transfers(transfer_id, from_store, to_store, status, "
            "fingerprint) VALUES (?, ?, ?, ?, ?)",
            (payload.transfer_id, payload.from_store, payload.to_store, T_OPEN,
             fingerprint),
        )
        conn.executemany(
            "INSERT INTO transfer_lines(transfer_id, sku_id, quantity) "
            "VALUES (?, ?, ?)",
            [(payload.transfer_id, line.sku_id, line.quantity)
             for line in payload.lines],
        )
        # 留货即硬占用：全部有效预约仍须同时兑现，否则整单回滚
        _check_global_feasibility(conn, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_transfer(conn, payload.transfer_id), True


# ---------------------------------------------------------------- 撤销


def cancel_transfer(conn: sqlite3.Connection, transfer_id: str) -> TransferOut:
    """商场撤销未发出的调拨单；重复撤销幂等；已发出/已结清不可撤销。

    撤销后留货立即退出可行性硬占用，可用于其他预约，无需清理动作。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        transfer = _get_transfer(conn, transfer_id)
        if transfer["status"] in (T_SHIPPED, T_SETTLED):
            raise ConflictError(
                "transfer_already_shipped", "调拨单已发出，不能撤销"
            )
        if transfer["status"] == T_OPEN:
            conn.execute(
                "UPDATE transfers SET status = ?, cancelled_at = ? "
                "WHERE transfer_id = ?",
                (T_CANCELLED, now, transfer_id),
            )
        # cancelled 重试：幂等返回当前状态
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_transfer(conn, transfer_id)


# ---------------------------------------------------------------- 发出


def ship_transfer(
    conn: sqlite3.Connection, store_id: str, transfer_id: str
) -> TransferOut:
    """发货店确认整单发出：整单从发货店未售总数扣除，全部件进入在途。

    重复发出幂等（不重复扣库存）；只有发货店能发出（其他门店统一 404）。
    发出后货不计入任何门店库存，收货店此时还不能拿它预约。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        transfer = _get_transfer(conn, transfer_id)
        if transfer["from_store"] != store_id:
            # 不泄露：对本店而言这张单不能以发货店身份操作
            raise NotFoundError(f"本店不存在待发出的调拨单: {transfer_id}")
        if transfer["status"] == T_CANCELLED:
            raise ConflictError("transfer_cancelled", "调拨单已撤销，不能发出")
        if transfer["status"] == T_OPEN:
            lines = _list_transfer_lines(conn, transfer_id)
            # 整单一次扣减；开单后的可行性约束与报量校验已保证库存足够，
            # 条件 UPDATE 兜底防超发；版本 +1 使旧盘点依据失效。
            for line in lines:
                cur = conn.execute(
                    "UPDATE store_inventory SET unsold_count = unsold_count - ?, "
                    "version = version + 1, updated_at = ? "
                    "WHERE store_id = ? AND sku_id = ? AND unsold_count >= ?",
                    (line["quantity"], now, transfer["from_store"],
                     line["sku_id"], line["quantity"]),
                )
                if cur.rowcount != 1:
                    raise ConflictError(
                        "inventory_shortage",
                        f"发货店 SKU {line['sku_id']} 实物不足，整单发出被拒绝",
                    )
            conn.execute(
                "UPDATE transfers SET status = ?, shipped_at = ? "
                "WHERE transfer_id = ?",
                (T_SHIPPED, now, transfer_id),
            )
        # shipped / settled 重试：幂等返回，不重复扣库存
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_transfer(conn, transfer_id)


# ---------------------------------------------------------------- 交接


def _bump_inventory(
    conn: sqlite3.Connection, store_id: str, sku_id: str, delta: int, now: str
) -> None:
    """接收门店库存 += delta（UPSERT），版本 +1 使旧盘点依据失效。"""
    conn.execute(
        "INSERT INTO store_inventory(store_id, sku_id, unsold_count, version, "
        "updated_at) VALUES (?, ?, ?, 1, ?) "
        "ON CONFLICT(store_id, sku_id) DO UPDATE SET "
        "unsold_count = store_inventory.unsold_count + excluded.unsold_count, "
        "version = store_inventory.version + 1, "
        "updated_at = excluded.updated_at",
        (store_id, sku_id, delta, now),
    )


def _apply_op(
    conn: sqlite3.Connection,
    transfer_id: str,
    payload: TransferOpIn,
    op_type: str,
    actor_store: str | None,
    role_column: str | None,
) -> TransferOut:
    """交接操作公共实现：收到 / 退回 / 损失。

    - 只能处理在途货（单状态 shipped 且各 SKU 不超过在途件数）；
    - 同操作号同内容重试幂等（即使该操作曾使整单结清）；同号异内容 409；
    - 收到/退回分别增加实际接收门店的未售库存；损失不加回库存；
    - 整单各件去向都明确时结清（settled）。
    """
    fingerprint = _op_fingerprint(op_type, payload)
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        transfer = _get_transfer(conn, transfer_id)
        if role_column is not None and transfer[role_column] != actor_store:
            # 不泄露：本店不能以该交接角色作用于这张单
            raise NotFoundError(f"本店不存在可如此交接的调拨单: {transfer_id}")

        # 幂等：同一操作号已登记过
        existing_op = conn.execute(
            "SELECT * FROM transfer_ops WHERE transfer_id = ? AND op_id = ?",
            (transfer_id, payload.op_id),
        ).fetchone()
        if existing_op is not None:
            if existing_op["op_type"] != op_type or \
                    existing_op["fingerprint"] != fingerprint:
                raise ConflictError(
                    "transfer_op_conflict",
                    f"操作号 {payload.op_id} 已以不同内容登记，拒绝重复使用",
                )
            # 同号同内容：不重复影响库存或交接结果
            conn.commit()
            return get_transfer(conn, transfer_id)

        if transfer["status"] != T_SHIPPED:
            raise ConflictError(
                "transfer_not_in_transit",
                f"调拨单当前状态 {transfer['status']}，没有在途货可交接",
            )

        lines_by_sku = {
            line["sku_id"]: line
            for line in _list_transfer_lines(conn, transfer_id)
        }
        unknown = sorted(set(l.sku_id for l in payload.lines) - lines_by_sku.keys())
        if unknown:
            raise BusinessError(
                "sku_not_in_transfer", f"调拨单内不存在这些 SKU: {unknown}"
            )
        for op_line in payload.lines:
            line = lines_by_sku[op_line.sku_id]
            in_transit = (
                line["quantity"] - line["received"] - line["returned"] - line["lost"]
            )
            if op_line.quantity > in_transit:
                raise ConflictError(
                    "not_in_transit",
                    f"SKU {op_line.sku_id} 在途仅剩 {in_transit} 件，"
                    f"不能交接 {op_line.quantity} 件",
                )

        conn.execute(
            "INSERT INTO transfer_ops(transfer_id, op_id, op_type, actor_store, "
            "fingerprint) VALUES (?, ?, ?, ?, ?)",
            (transfer_id, payload.op_id, op_type, actor_store, fingerprint),
        )
        conn.executemany(
            "INSERT INTO transfer_op_lines(transfer_id, op_id, sku_id, quantity) "
            "VALUES (?, ?, ?, ?)",
            [(transfer_id, payload.op_id, l.sku_id, l.quantity)
             for l in payload.lines],
        )

        column = {OP_RECEIVE: "received", OP_RETURN: "returned", OP_LOSS: "lost"}[
            op_type
        ]
        for op_line in payload.lines:
            # 条件 UPDATE 兜底「一件只能有一种最终去向」
            cur = conn.execute(
                f"UPDATE transfer_lines SET {column} = {column} + ? "
                f"WHERE transfer_id = ? AND sku_id = ? "
                f"AND received + returned + lost + ? <= quantity",
                (op_line.quantity, transfer_id, op_line.sku_id, op_line.quantity),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    "not_in_transit",
                    f"SKU {op_line.sku_id} 在途件数不足，交接被整体拒绝",
                )
            if op_type == OP_RECEIVE:
                _bump_inventory(conn, transfer["to_store"], op_line.sku_id,
                                op_line.quantity, now)
            elif op_type == OP_RETURN:
                _bump_inventory(conn, transfer["from_store"], op_line.sku_id,
                                op_line.quantity, now)
            # loss：不加回任何库存

        # 整单各件去向都明确才结清
        conn.execute(
            "UPDATE transfers SET status = ?, settled_at = ? "
            "WHERE transfer_id = ? AND status = ? AND NOT EXISTS ("
            "  SELECT 1 FROM transfer_lines WHERE transfer_id = ? "
            "  AND received + returned + lost < quantity)",
            (T_SETTLED, now, transfer_id, T_SHIPPED, transfer_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_transfer(conn, transfer_id)


def receive_transfer(
    conn: sqlite3.Connection, store_id: str, transfer_id: str,
    payload: TransferOpIn,
) -> TransferOut:
    """收货店分批确认收到：收货店未售库存增加。"""
    return _apply_op(
        conn, transfer_id, payload, OP_RECEIVE, store_id, "to_store"
    )


def return_transfer(
    conn: sqlite3.Connection, store_id: str, transfer_id: str,
    payload: TransferOpIn,
) -> TransferOut:
    """发货店确认实际退回：发货店未售库存增加。"""
    return _apply_op(
        conn, transfer_id, payload, OP_RETURN, store_id, "from_store"
    )


def loss_transfer(
    conn: sqlite3.Connection, transfer_id: str, payload: TransferOpIn
) -> TransferOut:
    """商场确认仍未交接的货已损失：不加回任何库存。"""
    return _apply_op(conn, transfer_id, payload, OP_LOSS, None, None)
