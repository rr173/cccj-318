"""到店提货预约：SKU 与门店报量、预约创建、固定清单、备妥、撤销、成交。

库存与承诺模型
==============

- 门店报量 ``store_inventory.unsold_count`` 是本店某 SKU **未售实物总数**，
  包括已经为预约留着的货；直接签单不经过预约库存。
- 预约不逐件锁定某条库存行，而是对「未固定单位」维护可接受门店集合，
  对「已固定/已备妥单位」记录不可改配的门店硬占用。
- 任意写操作后，所有有效预约（未失效、未撤销、未成交）必须能**同时**兑现。
  可行性按 SKU 拆成独立的二部 b-匹配（见 :mod:`app.matching`）：
  门店容量 = 报量 − 已固定到该店的同 SKU 硬占用，未固定单位按需匹配。
- 失效以时间谓词 ``expires_at <= now`` 为准并惰性标记状态：即使没有任何人
  清理，失效预约的单位也立即退出匹配，所占容量立刻可用于其他预约。

状态机
======

::

    预约: active ──固定(部分/全部)──> active（items: held -> fixed -> ready）
              ├──撤销──────────────> cancelled
              ├──到达失效时间──────> expired（惰性）
              └──成交──────────────> completed（生成已收款普通联营订单）

并发与持久化
============

所有写操作在单个 ``BEGIN IMMEDIATE`` 事务内完成，SQLite 单写者锁把并发请求
串行化为某个实际先后顺序；成交在同一事务内扣库存 + 写订单 + 改预约状态，
因此重启后不会出现「扣了货却没签成单」。所有判断基于提交后的同一快照。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from .errors import BusinessError, ConflictError, NotFoundError
from .matching import Unit, group_capacity, solve_sku
from .schemas import (
    FixPickListIn,
    InventoryBasisLineIn,
    InventoryBasisLineOut,
    InventoryBasisOut,
    InventoryLineIn,
    InventoryOut,
    ReservationCreateIn,
    ReservationItemOut,
    ReservationOut,
    SkuIn,
    SkuOut,
    StoreReservationItemOut,
)

# 预约/单位状态常量
R_ACTIVE = "active"
R_CANCELLED = "cancelled"
R_EXPIRED = "expired"
R_COMPLETED = "completed"

I_HELD = "held"
I_FIXED = "fixed"
I_READY = "ready"


# ---------------------------------------------------------------- 时间工具


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_text(dt: datetime) -> str:
    """统一存成 UTC 'YYYY-MM-DD HH:MM:SS'（SQLite 文本，字典序即时间序）。"""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def now_text() -> str:
    return to_utc_text(now_utc())


# ---------------------------------------------------------------- 基础读取


def _get_reservation(conn: sqlite3.Connection, reservation_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"预约不存在: {reservation_id}")
    return row


def _list_reservation_items(
    conn: sqlite3.Connection, reservation_id: str
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM reservation_items WHERE reservation_id = ? ORDER BY line_no",
        (reservation_id,),
    ).fetchall()


def _acceptable_stores(
    conn: sqlite3.Connection, reservation_id: str, line_no: int
) -> list[str]:
    rows = conn.execute(
        "SELECT store_id FROM reservation_item_stores "
        "WHERE reservation_id = ? AND line_no = ? ORDER BY store_id",
        (reservation_id, line_no),
    ).fetchall()
    return [r["store_id"] for r in rows]


def _mark_expired_locked(conn: sqlite3.Connection, now: str) -> None:
    """惰性失效（调用方持写事务）：把到期仍进行中的预约标记为 expired。

    库存释放本质由匹配时的时间谓词保证，这里只同步状态字段，使查询结果
    与真实生命周期一致。
    """
    conn.execute(
        "UPDATE reservations SET status = ?, expired_at = ? "
        "WHERE status = ? AND expires_at <= ?",
        (R_EXPIRED, now, R_ACTIVE, now),
    )


def sweep_expired(conn: sqlite3.Connection) -> None:
    """在每个写操作开始前独立提交一次惰性失效。

    单独成事务并立即提交：即使后续业务操作因校验失败而回滚，到期状态也已
    持久化，不依赖任何清理任务；失效预约的库存由时间谓词即时释放。
    仍经过 BEGIN IMMEDIATE 全局写锁，与其他写操作串行，语义可解释。
    """
    now = now_text()
    conn.execute("BEGIN IMMEDIATE")
    try:
        _mark_expired_locked(conn, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------- 可行性快照


def _active_item_rows(conn: sqlite3.Connection, now: str) -> list[sqlite3.Row]:
    """全部有效预约的商品单位（状态 active 且未到期）。"""
    return conn.execute(
        "SELECT ri.* FROM reservation_items ri "
        "JOIN reservations r ON r.reservation_id = ri.reservation_id "
        "WHERE r.status = ? AND r.expires_at > ? ORDER BY ri.reservation_id, ri.line_no",
        (R_ACTIVE, now),
    ).fetchall()


def _build_feasibility(
    conn: sqlite3.Connection, now: str
) -> tuple[dict[str, list[Unit]], dict[str, dict[str, int]]]:
    """构造逐 SKU 的 (未固定单位, 门店剩余容量)。

    门店容量 = 报量总数 − 有效预约中已固定/备妥到该店的硬占用
              − open 调拨单留在该店待发的硬占用。
    未固定单位只带可接受门店，参与最大流匹配。
    """
    inventory_rows = conn.execute(
        "SELECT store_id, sku_id, unsold_count FROM store_inventory"
    ).fetchall()
    capacities = group_capacity(
        (r["store_id"], r["sku_id"], r["unsold_count"]) for r in inventory_rows
    )

    # 硬占用：固定/备妥单位逐件扣减所属门店容量
    hard_rows = conn.execute(
        "SELECT ri.sku_id, ri.store_id, COUNT(*) AS cnt "
        "FROM reservation_items ri "
        "JOIN reservations r ON r.reservation_id = ri.reservation_id "
        "WHERE r.status = ? AND r.expires_at > ? AND ri.store_id IS NOT NULL "
        "GROUP BY ri.sku_id, ri.store_id",
        (R_ACTIVE, now),
    ).fetchall()
    for r in hard_rows:
        cap = capacities.setdefault(r["sku_id"], {})
        cap[r["store_id"]] = cap.get(r["store_id"], 0) - r["cnt"]

    # 硬占用：open 调拨单的待发件仍计在发货店未售总数里，
    # 但不能再承诺给提货预约，按 (发货店, SKU) 扣减容量
    transfer_rows = conn.execute(
        "SELECT tl.sku_id AS sku_id, t.from_store AS store_id, "
        "SUM(tl.quantity) AS cnt "
        "FROM transfer_lines tl "
        "JOIN transfers t ON t.transfer_id = tl.transfer_id "
        "WHERE t.status = 'open' GROUP BY tl.sku_id, t.from_store"
    ).fetchall()
    for r in transfer_rows:
        cap = capacities.setdefault(r["sku_id"], {})
        cap[r["store_id"]] = cap.get(r["store_id"], 0) - r["cnt"]

    per_sku_units: dict[str, list[Unit]] = {}
    for item in _active_item_rows(conn, now):
        if item["store_id"] is not None:
            continue  # 固定件已作为硬占用处理
        stores = tuple(
            _acceptable_stores(conn, item["reservation_id"], item["line_no"])
        )
        per_sku_units.setdefault(item["sku_id"], []).append(
            Unit(key=(item["reservation_id"], item["line_no"]), acceptable_stores=stores)
        )
    return per_sku_units, capacities


def _check_global_feasibility(conn: sqlite3.Connection, now: str) -> None:
    """有效预约无法同时兑现时抛 409（调用方在写事务内，随后整体回滚）。"""
    per_sku_units, capacities = _build_feasibility(conn, now)
    # 同时覆盖「只剩固定件」的 SKU：它们没有未固定单位、不会出现在
    # per_sku_units 中，但门店报量下调后固定硬占用可能已超过实物总数。
    all_skus = set(per_sku_units) | set(capacities)
    for sku_id in all_skus:
        if any(c < 0 for c in capacities.get(sku_id, {}).values()):
            raise ConflictError(
                "reservations_not_feasible",
                f"SKU {sku_id} 已固定占用超过门店实物总数，整次请求不生效",
            )
        units = per_sku_units.get(sku_id)
        if units and solve_sku(units, capacities.get(sku_id, {})) is None:
            raise ConflictError(
                "reservations_not_feasible",
                f"接受该请求后，SKU {sku_id} 的有效预约无法同时兑现，整次请求不生效",
            )


# ---------------------------------------------------------------- SKU 维护


def create_sku(conn: sqlite3.Connection, sku_id: str, payload: SkuIn) -> SkuOut:
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT 1 FROM skus WHERE sku_id = ?", (sku_id,)
        ).fetchone()
        if existing is not None:
            raise ConflictError("sku_exists", f"SKU 已存在: {sku_id}")
        conn.execute(
            "INSERT INTO skus(sku_id, name, price_cents) VALUES (?, ?, ?)",
            (sku_id, payload.name, payload.price_cents),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_sku(conn, sku_id)


def update_sku(conn: sqlite3.Connection, sku_id: str, payload: SkuIn) -> SkuOut:
    # 改名/改价只影响之后的新预约；已成立预约冻结的名称/单价不变
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT 1 FROM skus WHERE sku_id = ?", (sku_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"SKU 不存在: {sku_id}")
        conn.execute(
            "UPDATE skus SET name = ?, price_cents = ?, updated_at = datetime('now') "
            "WHERE sku_id = ?",
            (payload.name, payload.price_cents, sku_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_sku(conn, sku_id)


def get_sku(conn: sqlite3.Connection, sku_id: str) -> SkuOut:
    row = conn.execute("SELECT * FROM skus WHERE sku_id = ?", (sku_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"SKU 不存在: {sku_id}")
    return SkuOut(**dict(row))


def list_skus(conn: sqlite3.Connection) -> list[SkuOut]:
    rows = conn.execute("SELECT * FROM skus ORDER BY sku_id").fetchall()
    return [SkuOut(**dict(r)) for r in rows]


# ---------------------------------------------------------------- 门店报量


def report_inventory(
    conn: sqlite3.Connection,
    store_id: str,
    lines: list[InventoryLineIn],
    basis: list[InventoryBasisLineIn] | None = None,
) -> list[InventoryOut]:
    """门店以本店身份全量上报各 SKU 未售实物总数。

    上报后所有有效预约仍须能同时兑现、且不侵占 open 调拨单的待发留货，
    否则整次上报不生效。

    携带盘点依据（basis）时：依据须覆盖全部所报 SKU，且每个所报 SKU 的
    版本戳与当前一致——取得依据后若发生过报量、调拨库存变动或预约成交
    扣减，即使件数已变回原值，也整次拒绝（409），须重新取依据。
    每次成功报量使被报 SKU 版本 +1（即使件数没变）。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        if conn.execute(
            "SELECT 1 FROM stores WHERE store_id = ?", (store_id,)
        ).fetchone() is None:
            raise NotFoundError(f"门店不存在: {store_id}")

        sku_ids = [line.sku_id for line in lines]
        if len(sku_ids) != len(set(sku_ids)):
            raise BusinessError("duplicate_sku_line", "同一 SKU 在一次报量中只能出现一行")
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

        if basis is not None:
            basis_map = {b.sku_id: b.version for b in basis}
            uncovered = sorted(set(sku_ids) - basis_map.keys())
            if uncovered:
                raise BusinessError(
                    "basis_incomplete",
                    f"盘点依据未覆盖全部所报 SKU: {uncovered}，请重新取依据",
                )
            current = {
                r["sku_id"]: r["version"]
                for r in conn.execute(
                    f"SELECT sku_id, version FROM store_inventory WHERE store_id = ? "
                    f"AND sku_id IN ({','.join('?' for _ in sku_ids)})",
                    (store_id, *sku_ids),
                ).fetchall()
            }
            stale = sorted(
                sku for sku in sku_ids
                if basis_map[sku] != current.get(sku, 0)
            )
            if stale:
                raise ConflictError(
                    "stale_basis",
                    f"SKU {stale} 在盘点依据取得后发生过库存变动，"
                    f"整次盘点拒绝，请重新取得报量依据",
                )

        # UPSERT 全量覆盖本店被上报的 SKU；未上报的 SKU 维持原数。
        # 每次成功报量版本 +1：即使件数没变，也使此前取得的盘点依据失效。
        conn.executemany(
            "INSERT INTO store_inventory(store_id, sku_id, unsold_count, version, updated_at) "
            "VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(store_id, sku_id) DO UPDATE SET "
            "unsold_count = excluded.unsold_count, "
            "version = store_inventory.version + 1, "
            "updated_at = excluded.updated_at",
            [(store_id, line.sku_id, line.unsold_count, now) for line in lines],
        )
        _check_global_feasibility(conn, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    rows = conn.execute(
        f"SELECT * FROM store_inventory WHERE store_id = ? AND sku_id IN "
        f"({','.join('?' for _ in sku_ids)}) ORDER BY sku_id",
        (store_id, *sku_ids),
    ).fetchall()
    return [
        InventoryOut(
            store_id=r["store_id"],
            sku_id=r["sku_id"],
            unsold_count=r["unsold_count"],
            version=r["version"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]


def get_inventory_basis(conn: sqlite3.Connection, store_id: str) -> InventoryBasisOut:
    """本店各 SKU 的报量依据：当前版本戳与未售总数，随盘点结果一起提交。"""
    rows = conn.execute(
        "SELECT sku_id, unsold_count, version FROM store_inventory "
        "WHERE store_id = ? ORDER BY sku_id",
        (store_id,),
    ).fetchall()
    return InventoryBasisOut(
        store_id=store_id,
        captured_at=now_text(),
        lines=[
            InventoryBasisLineOut(
                sku_id=r["sku_id"],
                unsold_count=r["unsold_count"],
                version=r["version"],
            )
            for r in rows
        ],
    )


def list_inventory(
    conn: sqlite3.Connection, store_id: str | None = None
) -> list[InventoryOut]:
    if store_id is not None:
        rows = conn.execute(
            "SELECT * FROM store_inventory WHERE store_id = ? ORDER BY sku_id",
            (store_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM store_inventory ORDER BY store_id, sku_id"
        ).fetchall()
    return [
        InventoryOut(
            store_id=r["store_id"],
            sku_id=r["sku_id"],
            unsold_count=r["unsold_count"],
            version=r["version"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------- 预约创建


def _reservation_fingerprint(payload: ReservationCreateIn, expires_text: str) -> str:
    canonical = json.dumps(
        {
            "expires_at": expires_text,
            "threshold_cents": payload.threshold_cents,
            "discount_cents": payload.discount_cents,
            "items": [
                [
                    item.sku_id,
                    item.quantity,
                    sorted(item.acceptable_stores),
                ]
                for item in payload.items
            ],
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def create_reservation(
    conn: sqlite3.Connection, payload: ReservationCreateIn
) -> tuple[ReservationOut, bool]:
    """创建预约。返回 (预约视图, 是否新建)。

    同号同内容重试幂等（不重复占货）；同号不同内容 409；
    不复活已结束（撤销/失效/成交）的预约。
    """
    expires_text = to_utc_text(payload.expires_at)
    if expires_text <= now_text():
        raise BusinessError("reservation_already_expired", "失效时间必须晚于当前时间")
    fingerprint = _reservation_fingerprint(payload, expires_text)

    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()

        existing = conn.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?",
            (payload.reservation_id,),
        ).fetchone()
        if existing is not None:
            if existing["status"] != R_ACTIVE:
                raise ConflictError(
                    "reservation_finished",
                    "该预约号对应的预约已结束（撤销/失效/成交），不能复用或复活",
                )
            if existing["fingerprint"] != fingerprint:
                raise ConflictError(
                    "reservation_content_conflict",
                    "同一预约号已存在且请求内容不同，拒绝覆盖",
                )
            conn.commit()
            return get_reservation(conn, payload.reservation_id), False

        # 校验 SKU、门店与可接受门店
        sku_ids = [item.sku_id for item in payload.items]
        sku_rows = {
            r["sku_id"]: r
            for r in conn.execute(
                f"SELECT * FROM skus WHERE sku_id IN "
                f"({','.join('?' for _ in set(sku_ids))})",
                tuple(set(sku_ids)),
            ).fetchall()
        }
        missing_sku = sorted(set(sku_ids) - sku_rows.keys())
        if missing_sku:
            raise NotFoundError(f"SKU 不存在: {missing_sku}")

        all_stores = {
            s for item in payload.items for s in item.acceptable_stores
        }
        known_stores = {
            r["store_id"]
            for r in conn.execute(
                f"SELECT store_id FROM stores WHERE store_id IN "
                f"({','.join('?' for _ in all_stores)})",
                tuple(all_stores),
            ).fetchall()
        }
        missing_stores = sorted(all_stores - known_stores)
        if missing_stores:
            raise NotFoundError(f"门店不存在: {missing_stores}")

        # 展开为逐单位行；名称/单价在创建瞬间冻结
        original_total = 0
        expanded: list[tuple[str, str, int, list[str]]] = []
        for item in payload.items:
            sku = sku_rows[item.sku_id]
            original_total += sku["price_cents"] * item.quantity
            for _ in range(item.quantity):
                expanded.append(
                    (item.sku_id, sku["name"], sku["price_cents"],
                     list(item.acceptable_stores))
                )

        discount = (
            payload.discount_cents
            if original_total >= payload.threshold_cents
            else 0
        )
        payable = original_total - discount

        conn.execute(
            "INSERT INTO reservations(reservation_id, status, expires_at, "
            "threshold_cents, discount_cents, original_total, payable_cents, fingerprint) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload.reservation_id,
                R_ACTIVE,
                expires_text,
                payload.threshold_cents,
                payload.discount_cents,
                original_total,
                payable,
                fingerprint,
            ),
        )
        for line_no, (sku_id, name, price, stores) in enumerate(expanded, start=1):
            conn.execute(
                "INSERT INTO reservation_items(reservation_id, line_no, sku_id, "
                "name, price_cents, status) VALUES (?, ?, ?, ?, ?, ?)",
                (payload.reservation_id, line_no, sku_id, name, price, I_HELD),
            )
            conn.executemany(
                "INSERT INTO reservation_item_stores(reservation_id, line_no, store_id) "
                "VALUES (?, ?, ?)",
                [(payload.reservation_id, line_no, s) for s in stores],
            )

        # 接受新预约后，全部有效预约必须仍能同时兑现；否则整次请求回滚
        _check_global_feasibility(conn, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return get_reservation(conn, payload.reservation_id), True


# ---------------------------------------------------------------- 固定取货清单


def _require_active_locked(conn: sqlite3.Connection, reservation_id: str) -> sqlite3.Row:
    """取进行中的预约；已结束按语义拒绝（调用方持写事务）。"""
    reservation = _get_reservation(conn, reservation_id)
    now = now_text()
    if reservation["expires_at"] <= now or reservation["status"] == R_EXPIRED:
        conn.execute(
            "UPDATE reservations SET status = ?, expired_at = COALESCE(expired_at, ?) "
            "WHERE reservation_id = ? AND status = ?",
            (R_EXPIRED, now, reservation_id, R_ACTIVE),
        )
        raise ConflictError(
            "reservation_expired", "预约已到失效时间，不能再固定、备货或成交"
        )
    if reservation["status"] != R_ACTIVE:
        raise ConflictError(
            "reservation_not_active",
            f"预约当前状态 {reservation['status']}，不能固定取货清单",
        )
    return reservation


def fix_pick_list(
    conn: sqlite3.Connection, reservation_id: str, payload: FixPickListIn
) -> ReservationOut:
    """为每件单位确定一家可接受的店；固定后不可改，重取返回同一份清单。

    - 不传 assignments：系统按全局可行性自动固定全部未固定单位；
    - 逐件指定：门店必须在该件可接受范围内，且固定后其他有效预约仍可兑现。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        _require_active_locked(conn, reservation_id)

        items = _list_reservation_items(conn, reservation_id)
        held = [it for it in items if it["status"] == I_HELD]
        fixed = [it for it in items if it["status"] != I_HELD]

        chosen: dict[int, str] = {}
        if payload.assignments:
            by_line = {a.line_no: a.store_id for a in payload.assignments}
            unknown_lines = sorted(set(by_line) - {it["line_no"] for it in items})
            if unknown_lines:
                raise BusinessError(
                    "unknown_line_no", f"取货清单内不存在这些单位序号: {unknown_lines}"
                )
            # 已固定单位不接受改店：同店重试幂等，异店 409
            for it in fixed:
                if it["line_no"] in by_line:
                    if by_line[it["line_no"]] != it["store_id"]:
                        raise ConflictError(
                            "store_locked",
                            f"单位 {it['line_no']} 已固定门店 {it['store_id']}，不能改配",
                        )
            for it in held:
                if it["line_no"] not in by_line:
                    # 允许逐件固定：本次未指定的 held 单位维持未固定，可在
                    # 后续请求中继续固定（商场分件确定取货清单）。
                    continue
                acceptable = _acceptable_stores(conn, reservation_id, it["line_no"])
                store_id = by_line[it["line_no"]]
                if store_id not in acceptable:
                    raise BusinessError(
                        "store_not_acceptable",
                        f"单位 {it['line_no']} 不接受门店 {store_id}",
                    )
                chosen[it["line_no"]] = store_id
        else:
            # 自动固定：必须在「包含全部有效预约」的全局匹配里求解，再只取
            # 本预约单位的落点。不能只对本预约单位跑流——本单位可能被配到
            # 其他预约唯一可接受的门店，导致其余预约无法兑现。全局流可行
            # 时，其余单位按同一流量的残余分配仍可兑现。
            per_sku_units, capacities = _build_feasibility(conn, now)
            held_by_sku: dict[str, list[sqlite3.Row]] = {}
            for it in held:
                held_by_sku.setdefault(it["sku_id"], []).append(it)
            for sku_id, sku_held in held_by_sku.items():
                target_keys = {(reservation_id, it["line_no"]) for it in sku_held}
                assignment = solve_sku(
                    per_sku_units.get(sku_id, []), capacities.get(sku_id, {})
                )
                if assignment is None:
                    raise ConflictError(
                        "cannot_fix",
                        f"SKU {sku_id} 当前无法在保证全部预约可兑现的前提下"
                        f"为预约 {reservation_id} 固定门店",
                    )
                for key in target_keys:
                    # 全局流覆盖全部未固定单位，目标单位必然在解中
                    chosen[key[1]] = assignment[key]

        # 先应用本次固定，再用全局可行性（含硬占用扣减）兜底校验：
        # 逐件指定时必须保证其他有效预约仍能同时兑现。
        for line_no, store_id in chosen.items():
            conn.execute(
                "UPDATE reservation_items SET status = ?, store_id = ? "
                "WHERE reservation_id = ? AND line_no = ? AND status = ?",
                (I_FIXED, store_id, reservation_id, line_no, I_HELD),
            )
        if chosen:
            conn.execute(
                "UPDATE reservations SET fixed_at = COALESCE(fixed_at, ?) "
                "WHERE reservation_id = ?",
                (now, reservation_id),
            )
        _check_global_feasibility(conn, now)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_reservation(conn, reservation_id)


# ---------------------------------------------------------------- 门店备妥


def list_store_reservation_items(
    conn: sqlite3.Connection, store_id: str
) -> list[StoreReservationItemOut]:
    """门店只能看到本店被分到（fixed/ready）的单位，看不到他店备货明细。"""
    now = now_text()
    rows = conn.execute(
        "SELECT ri.* FROM reservation_items ri "
        "JOIN reservations r ON r.reservation_id = ri.reservation_id "
        "WHERE ri.store_id = ? AND r.status = ? AND r.expires_at > ? "
        "ORDER BY ri.reservation_id, ri.line_no",
        (store_id, R_ACTIVE, now),
    ).fetchall()
    return [
        StoreReservationItemOut(
            reservation_id=r["reservation_id"],
            line_no=r["line_no"],
            sku_id=r["sku_id"],
            name=r["name"],
            price_cents=r["price_cents"],
            status=r["status"],
            ready_at=r["ready_at"],
        )
        for r in rows
    ]


def mark_item_ready(
    conn: sqlite3.Connection, store_id: str, reservation_id: str, line_no: int
) -> StoreReservationItemOut:
    """本店确认备妥分到本店的单位；重复备妥幂等，他店单位统一 404。"""
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        item = conn.execute(
            "SELECT * FROM reservation_items WHERE reservation_id = ? AND line_no = ?",
            (reservation_id, line_no),
        ).fetchone()
        if item is None or item["store_id"] != store_id:
            # 不泄露他店/不存在单位的任何信息
            raise NotFoundError(f"本店不存在该预约单位: {reservation_id}#{line_no}")

        reservation = _get_reservation(conn, reservation_id)
        if reservation["status"] != R_ACTIVE or reservation["expires_at"] <= now:
            raise ConflictError(
                "reservation_expired", "预约已失效或结束，不能再备货"
            )
        if item["status"] == I_HELD:
            raise ConflictError("not_fixed", "该单位尚未固定到本店，不能备妥")

        if item["status"] == I_FIXED:
            conn.execute(
                "UPDATE reservation_items SET status = ?, ready_at = ? "
                "WHERE reservation_id = ? AND line_no = ?",
                (I_READY, now, reservation_id, line_no),
            )
        # ready 重试：幂等返回
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    row = conn.execute(
        "SELECT * FROM reservation_items WHERE reservation_id = ? AND line_no = ?",
        (reservation_id, line_no),
    ).fetchone()
    return StoreReservationItemOut(
        reservation_id=row["reservation_id"],
        line_no=row["line_no"],
        sku_id=row["sku_id"],
        name=row["name"],
        price_cents=row["price_cents"],
        status=row["status"],
        ready_at=row["ready_at"],
    )


# ---------------------------------------------------------------- 撤销


def cancel_reservation(conn: sqlite3.Connection, reservation_id: str) -> ReservationOut:
    """撤销未成交预约；重复撤销幂等；成交后不可撤销。

    撤销（与失效）后单位立即退出可行性匹配，所占容量立即可用，无需清理。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        reservation = _get_reservation(conn, reservation_id)
        if reservation["status"] == R_COMPLETED:
            raise ConflictError(
                "reservation_completed", "预约已成交，不能撤销"
            )
        if reservation["status"] == R_ACTIVE:
            conn.execute(
                "UPDATE reservations SET status = ?, cancelled_at = ? "
                "WHERE reservation_id = ?",
                (R_CANCELLED, now, reservation_id),
            )
        # cancelled / expired 重试：幂等返回当前状态
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_reservation(conn, reservation_id)


# ---------------------------------------------------------------- 成交


def complete_reservation(
    conn: sqlite3.Connection,
    reservation_id: str,
    paid_cents: int,
    requested_order_id: str | None = None,
) -> tuple[ReservationOut, str]:
    """以本地收款结果成交，返回 (预约视图, 订单号)。

    只有实收等于预约冻结应付才一次扣掉各店实际售出库存并生成已收款普通订单；
    成交重试返回同一订单、不重复扣货；矛盾收款金额 409。
    订单号默认 RO-<预约号>，也可由商场显式指定。
    """
    sweep_expired(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = now_text()
        reservation = _get_reservation(conn, reservation_id)

        if reservation["status"] == R_COMPLETED:
            # 成交重试：同一订单、同一实收幂等；矛盾金额或矛盾订单号拒绝
            if paid_cents != reservation["completed_paid_cents"]:
                raise ConflictError(
                    "payment_conflict",
                    f"预约已成交且实收为 {reservation['completed_paid_cents']}，"
                    f"与本次金额 {paid_cents} 矛盾",
                )
            if requested_order_id is not None and \
                    requested_order_id != reservation["order_id"]:
                raise ConflictError(
                    "order_id_conflict",
                    f"预约已成交为订单 {reservation['order_id']}，"
                    f"不能改用订单号 {requested_order_id}",
                )
            conn.commit()
            return get_reservation(conn, reservation_id), reservation["order_id"]

        if reservation["status"] == R_EXPIRED or reservation["expires_at"] <= now:
            raise ConflictError(
                "reservation_expired", "预约已到失效时间，不能成交"
            )
        if reservation["status"] == R_CANCELLED:
            raise ConflictError("reservation_cancelled", "预约已撤销，不能成交")
        if paid_cents != reservation["payable_cents"]:
            raise BusinessError(
                "payment_mismatch",
                f"实收 {paid_cents} 与预约冻结应付 {reservation['payable_cents']} 不一致",
            )

        items = _list_reservation_items(conn, reservation_id)
        not_ready = [it["line_no"] for it in items if it["status"] != I_READY]
        if not_ready:
            raise ConflictError(
                "not_all_ready", f"尚有单位未备妥，不能成交: {not_ready}"
            )

        # 扣减各店实际售出库存（同店同 SKU 汇总后一次扣）。固定/备妥阶段的
        # 可行性校验已保证库存足够，这里再用条件 UPDATE 兜底防超卖。
        # 成交扣减是库存变动：版本 +1，使此前取得的盘点依据失效。
        sold: dict[tuple[str, str], int] = {}
        for it in items:
            sold[(it["store_id"], it["sku_id"])] = sold.get(
                (it["store_id"], it["sku_id"]), 0
            ) + 1
        for (store_id, sku_id), qty in sold.items():
            cur = conn.execute(
                "UPDATE store_inventory SET unsold_count = unsold_count - ?, "
                "version = version + 1, updated_at = ? "
                "WHERE store_id = ? AND sku_id = ? AND unsold_count >= ?",
                (qty, now, store_id, sku_id, qty),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    "inventory_shortage",
                    f"门店 {store_id} 的 SKU {sku_id} 实物不足，成交被整体拒绝",
                )

        # 生成普通联营订单：门店/名称/价格与预约相符，且直接登记为已收款。
        # 后续核账、退款、打款完全沿用既有订单规则。
        order_id = requested_order_id or f"RO-{reservation_id}"
        existing_order = conn.execute(
            "SELECT 1 FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if existing_order is not None:
            # 撞号（例如与直接签单同号）：整体拒绝，由调用方换号重试
            raise ConflictError(
                "order_exists", f"订单号已被占用: {order_id}"
            )
        conn.execute(
            "INSERT INTO orders(order_id, threshold_cents, discount_cents, "
            "original_total, payable_cents, paid_cents, paid_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                reservation["threshold_cents"],
                reservation["discount_cents"],
                reservation["original_total"],
                reservation["payable_cents"],
                paid_cents,
                now,
            ),
        )
        conn.executemany(
            "INSERT INTO order_items(item_id, order_id, store_id, name, "
            "price_cents, settlement_cents, status) VALUES (?, ?, ?, ?, ?, ?, 'signed')",
            [
                (
                    f"{order_id}-{it['line_no']}",
                    order_id,
                    it["store_id"],
                    it["name"],
                    it["price_cents"],
                    it["price_cents"],
                )
                for it in items
            ],
        )

        conn.execute(
            "UPDATE reservations SET status = ?, completed_paid_cents = ?, "
            "order_id = ?, completed_at = ? WHERE reservation_id = ?",
            (R_COMPLETED, paid_cents, order_id, now, reservation_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return get_reservation(conn, reservation_id), order_id


# ---------------------------------------------------------------- 序列化/查询


def _reservation_out(conn: sqlite3.Connection, row: sqlite3.Row) -> ReservationOut:
    items = _list_reservation_items(conn, row["reservation_id"])
    out_items = [
        ReservationItemOut(
            line_no=it["line_no"],
            sku_id=it["sku_id"],
            name=it["name"],
            price_cents=it["price_cents"],
            status=it["status"],
            store_id=it["store_id"],
            ready_at=it["ready_at"],
            acceptable_stores=_acceptable_stores(
                conn, row["reservation_id"], it["line_no"]
            ),
        )
        for it in items
    ]
    # 只读视图也按时间谓词呈现真实生命周期：到期行即使尚未被写操作
    # 惰性改写，也立即显示为 expired（库存释放本就不依赖该行被清理）。
    effective_status = row["status"]
    if effective_status == R_ACTIVE and row["expires_at"] <= now_text():
        effective_status = R_EXPIRED
    return ReservationOut(
        reservation_id=row["reservation_id"],
        status=effective_status,
        expires_at=row["expires_at"],
        threshold_cents=row["threshold_cents"],
        discount_cents=row["discount_cents"],
        original_total=row["original_total"],
        payable_cents=row["payable_cents"],
        order_id=row["order_id"],
        created_at=row["created_at"],
        fixed_at=row["fixed_at"],
        cancelled_at=row["cancelled_at"],
        expired_at=row["expired_at"],
        completed_at=row["completed_at"],
        items=out_items,
    )


def get_reservation(conn: sqlite3.Connection, reservation_id: str) -> ReservationOut:
    return _reservation_out(conn, _get_reservation(conn, reservation_id))


def list_reservations(
    conn: sqlite3.Connection, include_finished: bool
) -> list[ReservationOut]:
    if include_finished:
        rows = conn.execute(
            "SELECT * FROM reservations ORDER BY rowid"
        ).fetchall()
    else:
        now = now_text()
        # 进行中：status=active 且未到期（到期行会在下次写操作时惰性转 expired）
        rows = conn.execute(
            "SELECT * FROM reservations WHERE status = ? AND expires_at > ? ORDER BY rowid",
            (R_ACTIVE, now),
        ).fetchall()
    return [_reservation_out(conn, r) for r in rows]
