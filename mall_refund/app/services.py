"""核心业务服务：签单、本地收款、门店验收、退款结算与核账查询。

核账模型（金额单位均为整数分）
==============================

签单冻结
--------
- 每件商品冻结原价 price，商户结算额 settlement = price（满减不摊给门店）；
- 订单只使用一档满减：原价合计 >= 门槛时满减生效，签单应付 = 原价合计 - 满减，
  满减由商场承担；满减额不得高于门槛。

每轮退款结算
------------
设退件原价合计为 R，本轮结算前保留商品原价为 P0、其应付为 pay0，
本轮结算后保留原价 P1 = P0 - R，按 P1 重新判断满减是否有效：

    客户累计应退 A = 原实付 - 保留应付(P1)
    本轮新增应退 dA = A - 上一轮 A（可能为负：满减失效时）
    待补余额 B、累计实退 F 的更新规则（净差恒等于 A）：
      1) dA < 0：新增待补 -dA，B += -dA，本轮实退 0；
      2) dA >= 0：先冲待补 min(dA, B)，剩余 dA - 冲抵 才是本轮实退。
    恒等式 F - B = A 始终成立，因此分多次退与一次性退相同商品，
    最终净客户差额完全一致；不会出现负数退款。

商户侧：按本店实际进入本轮退款的件，逐件冲回其冻结原结算额。
商场侧：满减失效只减少商场承担额（mall_bearing_delta = 原承担 - 现承担），
不向任何门店分摊。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Iterable

from .errors import BusinessError, ConflictError, NotFoundError
from .payouts import trim_draft_lines_for_store
from .schemas import ItemIn, OrderCreateIn, RefundOut, StoreChargebackOut


# ---------------------------------------------------------------- 基础查询


def _get_order(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"订单不存在: {order_id}")
    return row


def _list_items(conn: sqlite3.Connection, order_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY item_id", (order_id,)
    ).fetchall()


def _applied_discount(total_cents: int, threshold: int, discount: int) -> int:
    """按给定商品总额重新判断一档满减是否有效。"""
    return discount if total_cents >= threshold else 0


# ---------------------------------------------------------------- 签单


def create_order(conn: sqlite3.Connection, payload: OrderCreateIn) -> sqlite3.Row:
    if payload.discount_cents > payload.threshold_cents:
        raise BusinessError("invalid_discount", "满减额不得高于满减门槛")

    # 门店必须存在；商品编号全局唯一
    store_ids = {it.store_id for it in payload.items}
    placeholders = ",".join("?" for _ in store_ids)
    found = {
        r["store_id"]
        for r in conn.execute(
            f"SELECT store_id FROM stores WHERE store_id IN ({placeholders})",
            tuple(store_ids),
        )
    }
    missing = store_ids - found
    if missing:
        raise NotFoundError(f"门店不存在: {sorted(missing)}")

    item_ids = [it.item_id for it in payload.items]
    if len(set(item_ids)) != len(item_ids):
        raise BusinessError("duplicate_item", "订单内商品编号重复")
    dup = conn.execute(
        f"SELECT item_id FROM order_items WHERE item_id IN ({','.join('?' for _ in item_ids)})",
        item_ids,
    ).fetchall()
    if dup:
        raise ConflictError("item_exists", f"商品编号已被使用: {dup[0]['item_id']}")

    original_total = sum(it.price_cents for it in payload.items)
    discount = _applied_discount(
        original_total, payload.threshold_cents, payload.discount_cents
    )
    payable = original_total - discount  # discount<=threshold<=原价合计，必非负

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO orders(order_id, threshold_cents, discount_cents, "
            "original_total, payable_cents) VALUES (?, ?, ?, ?, ?)",
            (
                payload.order_id,
                payload.threshold_cents,
                payload.discount_cents,
                original_total,
                payable,
            ),
        )
        conn.executemany(
            "INSERT INTO order_items(item_id, order_id, store_id, name, "
            "price_cents, settlement_cents, status) VALUES (?, ?, ?, ?, ?, ?, 'signed')",
            [
                (
                    it.item_id,
                    payload.order_id,
                    it.store_id,
                    it.name,
                    it.price_cents,
                    it.price_cents,  # 签单冻结：商户结算额 = 原价
                )
                for it in payload.items
            ],
        )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        raise ConflictError("constraint_violated", "数据唯一约束冲突，请重试")
    except Exception:
        conn.rollback()
        raise
    return _get_order(conn, payload.order_id)


# ---------------------------------------------------------------- 首次收款


def record_payment(conn: sqlite3.Connection, order_id: str, paid_cents: int) -> sqlite3.Row:
    order = _get_order(conn, order_id)
    if order["paid_cents"] is not None:
        raise ConflictError("already_paid", "该订单已录入首次收款，不能重复登记")
    # 本地录入的收款结果必须与签单应付完全一致，不接支付系统
    if paid_cents != order["payable_cents"]:
        raise BusinessError(
            "payment_mismatch",
            f"收款金额 {paid_cents} 与签单应付 {order['payable_cents']} 不一致",
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE orders SET paid_cents = ?, paid_at = datetime('now') "
            "WHERE order_id = ? AND paid_cents IS NULL",
            (paid_cents, order_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return _get_order(conn, order_id)


# ---------------------------------------------------------------- 门店验收


def list_store_items(
    conn: sqlite3.Connection, store_id: str, order_id: str | None
) -> list[sqlite3.Row]:
    """门店只能读取本店商品明细（SQL 层即过滤 store_id，天然隔离）。"""
    if order_id is not None:
        return conn.execute(
            "SELECT * FROM order_items WHERE store_id = ? AND order_id = ? "
            "ORDER BY item_id",
            (store_id, order_id),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM order_items WHERE store_id = ? ORDER BY order_id, item_id",
        (store_id,),
    ).fetchall()


def confirm_return(
    conn: sqlite3.Connection, store_id: str, item_id: str
) -> sqlite3.Row:
    """本店确认退件。本店不能替另一店验收，重复确认不能重复退。"""
    item = conn.execute(
        "SELECT * FROM order_items WHERE item_id = ?", (item_id,)
    ).fetchone()
    # 对无权限/不存在统一返回 404，不向门店泄露其他店的商品明细
    if item is None or item["store_id"] != store_id:
        raise NotFoundError(f"本店不存在该商品: {item_id}")
    if item["status"] == "refunded":
        raise ConflictError("already_refunded", "该退件已进入退款结算")

    conn.execute("BEGIN IMMEDIATE")
    try:
        exists = conn.execute(
            "SELECT 1 FROM return_confirmations WHERE item_id = ?", (item_id,)
        ).fetchone()
        if exists:
            raise ConflictError("already_confirmed", "该退件已由本店确认，请勿重复确认")
        conn.execute(
            "INSERT INTO return_confirmations(item_id, store_id, order_id) "
            "VALUES (?, ?, ?)",
            (item_id, item["store_id"], item["order_id"]),
        )
        conn.execute(
            "UPDATE order_items SET status = 'confirmed' WHERE item_id = ? AND status = 'signed'",
            (item_id,),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return conn.execute(
        "SELECT * FROM return_confirmations WHERE item_id = ?", (item_id,)
    ).fetchone()


# ---------------------------------------------------------------- 退款结算


def _refund_out(conn: sqlite3.Connection, refund_row: sqlite3.Row) -> RefundOut:
    rows = conn.execute(
        "SELECT * FROM refund_items WHERE refund_id = ? ORDER BY item_id",
        (refund_row["refund_id"],),
    ).fetchall()
    grouped: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        grouped[r["store_id"]].append(r["settlement_cents"])
    return RefundOut(
        refund_id=refund_row["refund_id"],
        order_id=refund_row["order_id"],
        item_ids=[r["item_id"] for r in rows],
        retained_payable=refund_row["retained_payable"],
        cumulative_due=refund_row["cumulative_due"],
        customer_refund=refund_row["customer_refund"],
        receivable_delta=refund_row["receivable_delta"],
        merchant_chargeback=refund_row["merchant_chargeback"],
        mall_bearing_delta=refund_row["mall_bearing_delta"],
        store_chargebacks=[
            StoreChargebackOut(
                store_id=sid,
                item_count=len(vals),
                chargeback_cents=sum(vals),
            )
            for sid, vals in sorted(grouped.items())
        ],
        created_at=refund_row["created_at"],
    )


def settle_refund(
    conn: sqlite3.Connection, order_id: str, raw_item_ids: Iterable[str]
) -> RefundOut:
    order = _get_order(conn, order_id)
    if order["paid_cents"] is None:
        raise BusinessError("order_unpaid", "订单尚未录入首次收款，不能退款结算")

    item_ids = list(dict.fromkeys(raw_item_ids))  # 去重但保留顺序
    if not item_ids:
        raise BusinessError("empty_refund", "退款必须包含至少一件商品")

    # 整个退款结算在一个 IMMEDIATE 事务内：先拿订单级写锁，
    # 并发的另一个结算会在 BEGIN 处等待，随后靠 refund_items 的
    # UNIQUE(item_id) 约束兜底，同一退件绝不会被使用两次。
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            f"SELECT * FROM order_items WHERE order_id = ? AND item_id IN "
            f"({','.join('?' for _ in item_ids)})",
            (order_id, *item_ids),
        ).fetchall()
        by_id = {r["item_id"]: r for r in rows}
        unknown = [i for i in item_ids if i not in by_id]
        if unknown:
            raise NotFoundError(f"订单内不存在该商品: {unknown}")

        not_confirmed = [
            r["item_id"] for r in rows if r["status"] != "confirmed"
        ]
        if not_confirmed:
            raise ConflictError(
                "not_confirmed",
                f"商品未经本店验收确认或已退款，不能结算: {not_confirmed}",
            )

        all_items = _list_items(conn, order_id)
        current_remaining = [it for it in all_items if it["status"] != "refunded"]
        retained_original = (
            sum(it["price_cents"] for it in current_remaining)
            - sum(r["price_cents"] for r in rows)
        )

        threshold, discount = order["threshold_cents"], order["discount_cents"]
        old_discount = _applied_discount(
            sum(it["price_cents"] for it in current_remaining), threshold, discount
        )
        new_discount = _applied_discount(retained_original, threshold, discount)
        retained_payable = retained_original - new_discount

        # 客户累计应退 = 原实付 - 保留商品应付（可能为负，负即客户净欠商场）
        # 注意必须取「最新一轮」的累计应退，不能用 MAX：满减失效会使
        # 累计应退下降，历史峰值不代表当前状态。
        prev_row = conn.execute(
            "SELECT cumulative_due FROM refunds WHERE order_id = ? "
            "ORDER BY refund_id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        prev_cumulative = prev_row["cumulative_due"] if prev_row else 0
        cumulative_due = order["paid_cents"] - retained_payable
        delta_due = cumulative_due - prev_cumulative

        # 当前未冲平的客户待补余额 = 历史待补登记 - 历史冲销（delta 有正有负）
        prev_receivable = conn.execute(
            "SELECT COALESCE(SUM(receivable_delta), 0) AS v FROM refunds WHERE order_id = ?",
            (order_id,),
        ).fetchone()["v"]

        if delta_due < 0:
            # 累计应退变少：记客户待补，不产生负数退款
            customer_refund = 0
            receivable_delta = -delta_due
        else:
            # 应退先冲待补，冲平后的余额才是本轮实际退款
            offset = min(delta_due, prev_receivable)
            customer_refund = delta_due - offset
            receivable_delta = -offset

        merchant_chargeback = sum(r["settlement_cents"] for r in rows)
        mall_bearing_delta = old_discount - new_discount  # 满减失效释放，恒 >= 0

        cur = conn.execute(
            "INSERT INTO refunds(order_id, retained_payable, cumulative_due, "
            "customer_refund, receivable_delta, merchant_chargeback, mall_bearing_delta) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                retained_payable,
                cumulative_due,
                customer_refund,
                receivable_delta,
                merchant_chargeback,
                mall_bearing_delta,
            ),
        )
        refund_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO refund_items(refund_id, item_id, order_id, store_id, "
            "settlement_cents) VALUES (?, ?, ?, ?, ?)",
            [
                (refund_id, r["item_id"], order_id, r["store_id"], r["settlement_cents"])
                for r in rows
            ],
        )
        conn.executemany(
            "UPDATE order_items SET status = 'refunded' WHERE item_id = ?",
            [(r["item_id"],) for r in rows],
        )
        # 退款冲回立即生效；若某店余额已不足以覆盖其未送出的打款占用，
        # 只削减该店草稿行（不碰其他店、不碰已送指令、不使退款失效）。
        for store_id in {r["store_id"] for r in rows}:
            trim_draft_lines_for_store(conn, store_id)
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        # 并发兜底：refund_items.UNIQUE(item_id) 命中，说明同一退件
        # 已被另一个结算事务占用
        raise ConflictError(
            "item_already_refunded", "存在已被其他退款结算占用的退件，请重试"
        )
    except Exception:
        conn.rollback()
        raise

    refund_row = conn.execute(
        "SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)
    ).fetchone()
    return _refund_out(conn, refund_row)


# ---------------------------------------------------------------- 核账查询


def _aggregate_store_chargebacks(
    conn: sqlite3.Connection, order_id: str
) -> list[StoreChargebackOut]:
    rows = conn.execute(
        "SELECT store_id, COUNT(*) AS cnt, SUM(settlement_cents) AS total "
        "FROM refund_items WHERE order_id = ? GROUP BY store_id ORDER BY store_id",
        (order_id,),
    ).fetchall()
    return [
        StoreChargebackOut(
            store_id=r["store_id"],
            item_count=r["cnt"],
            chargeback_cents=r["total"],
        )
        for r in rows
    ]


def get_reconciliation(conn: sqlite3.Connection, order_id: str) -> dict:
    order = _get_order(conn, order_id)
    refund_rows = conn.execute(
        "SELECT * FROM refunds WHERE order_id = ? ORDER BY refund_id", (order_id,)
    ).fetchall()
    refunds = [_refund_out(conn, r) for r in refund_rows]

    total_refunded = sum(r.customer_refund for r in refunds)
    total_receivable = sum(r.receivable_delta for r in refunds)
    total_mall_released = sum(r.mall_bearing_delta for r in refunds)

    all_items = _list_items(conn, order_id)
    retained = [it for it in all_items if it["status"] != "refunded"]
    retained_original = sum(it["price_cents"] for it in retained)
    current_discount = _applied_discount(
        retained_original, order["threshold_cents"], order["discount_cents"]
    )
    retained_payable = retained_original - current_discount

    signed_discount = order["original_total"] - order["payable_cents"]

    return {
        "order_id": order_id,
        "original_total": order["original_total"],
        "threshold_cents": order["threshold_cents"],
        "discount_cents": order["discount_cents"],
        "signed_payable": order["payable_cents"],
        "paid_cents": order["paid_cents"],
        "total_customer_refunded": total_refunded,
        "total_customer_receivable": total_receivable,
        "store_chargebacks": _aggregate_store_chargebacks(conn, order_id),
        "mall_bearing_signed": signed_discount,
        "mall_bearing_released": total_mall_released,
        "mall_bearing_current": signed_discount - total_mall_released,
        "retained_original": retained_original,
        "retained_payable": retained_payable,
        "refund_count": len(refunds),
        "refunds": refunds,
    }


def get_customer_ledger(conn: sqlite3.Connection, order_id: str) -> dict:
    """客户视角：只能看到自己订单的实退与待补总额，不含任何门店明细。"""
    order = _get_order(conn, order_id)
    agg = conn.execute(
        "SELECT COALESCE(SUM(customer_refund), 0) AS refunded, "
        "COALESCE(SUM(receivable_delta), 0) AS receivable "
        "FROM refunds WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    return {
        "order_id": order_id,
        "paid_cents": order["paid_cents"],
        "total_customer_refunded": agg["refunded"],
        "total_customer_receivable": agg["receivable"],
    }
