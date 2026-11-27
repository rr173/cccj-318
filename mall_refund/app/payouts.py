"""商户打款：开单、撤销、送银行、回执核销与门店额度台账。

金额单位均为整数分。这里的「应付款」只由退款模块产生的两件事驱动：

1. 订单已登记首次收款后，其商品按**签单时冻结的商户结算额**计入本店应付款；
2. 已进入退款结算的退件，按本店冻结结算额从应付款中冲回；
   仅验收（confirmed）而未退款的商品不冲回。

门店额度恒等式（全部按店独立计算，绝不跨店抵扣）::

    余额 balance = 应付款 accrued
                 - 银行已到账 arrived
                 - 已送未回 in_transit
                 - 未送出待送占用 draft_hold

    可再安排 available = max(0, balance)
    本店欠额 owed      = max(0, -balance)

其中「银行已确认的打款」才真正从应付款中扣除；已送未回与未送出的行都只是
占用额度。因此退款冲回后余额可能为负：已送银行的指令不可改，欠额保留在
本店，由后续入账（新的应付款）自然冲抵。

打款单状态机::

    draft --send--> sent
      |
      +--cancel--> cancelled

- draft：每店一行，金额只会在退款冲回导致额度不足时按**开单先后从新到旧**
  被削减（削到够为止，仍不够则全部减至零），且削减后不再自动恢复；
- sent：送出瞬间按各行当时的非零金额生成不可变的银行指令；
- 银行回执按指令行（instruction_id）分别核销，到账/失败均需与原指令金额一致。

并发：所有写操作都使用 ``BEGIN IMMEDIATE``，由 SQLite 单写者锁把并发请求
串行化为某个实际先后顺序，因此不会出现「半张单」或一半更新。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager

from .errors import BusinessError, ConflictError, NotFoundError
from .schemas import (
    PayoutCreateIn,
    PayoutLineOut,
    PayoutOut,
    StoreAccountOut,
    StorePayoutLineOut,
)


# 打款单状态常量
PAYOUT_DRAFT = "draft"
PAYOUT_SENT = "sent"
PAYOUT_CANCELLED = "cancelled"


# ---------------------------------------------------------------- 额度台账


@contextmanager
def _read_snapshot(conn: sqlite3.Connection):
    """只读一致性快照：多表读取在 WAL 下看到同一时刻的数据，避免半更新。

    可重入：若连接已在事务/快照中（如缓存输出嵌套调用），不再另起 BEGIN。
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _accrued_cents(conn: sqlite3.Connection, store_id: str) -> int:
    """本店累计应付款：已收款订单中未退款的商品按冻结结算额计。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(oi.settlement_cents), 0) AS v "
        "FROM order_items oi JOIN orders o ON o.order_id = oi.order_id "
        "WHERE oi.store_id = ? AND o.paid_cents IS NOT NULL "
        "AND oi.status <> 'refunded'",
        (store_id,),
    ).fetchone()
    return row["v"]


def _bank_totals(conn: sqlite3.Connection, store_id: str) -> tuple[int, int]:
    """返回 (已到账, 在途) 的银行指令金额合计。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN result = 'arrived' THEN amount_cents END), 0) AS arrived, "
        "COALESCE(SUM(CASE WHEN result = 'pending' THEN amount_cents END), 0) AS pending "
        "FROM bank_instructions WHERE store_id = ?",
        (store_id,),
    ).fetchone()
    return row["arrived"], row["pending"]


def _draft_hold_cents(conn: sqlite3.Connection, store_id: str) -> int:
    """本店未送出打款行的占用合计（已送/已撤销不计入）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(pl.amount_cents), 0) AS v "
        "FROM payout_lines pl JOIN payouts p ON p.payout_id = pl.payout_id "
        "WHERE pl.store_id = ? AND p.status = ?",
        (store_id, PAYOUT_DRAFT),
    ).fetchone()
    return row["v"]


def _balance(conn: sqlite3.Connection, store_id: str) -> int:
    accrued = _accrued_cents(conn, store_id)
    arrived, pending = _bank_totals(conn, store_id)
    return accrued - arrived - pending - _draft_hold_cents(conn, store_id)


def store_account(conn: sqlite3.Connection, store_id: str) -> StoreAccountOut:
    with _read_snapshot(conn):
        accrued = _accrued_cents(conn, store_id)
        arrived, pending = _bank_totals(conn, store_id)
        draft_hold = _draft_hold_cents(conn, store_id)
    balance = accrued - arrived - pending - draft_hold
    return StoreAccountOut(
        store_id=store_id,
        accrued_cents=accrued,
        arrived_cents=arrived,
        in_transit_cents=pending,
        draft_hold_cents=draft_hold,
        available_cents=max(0, balance),
        owed_cents=max(0, -balance),
    )


def trim_draft_lines_for_store(conn: sqlite3.Connection, store_id: str) -> None:
    """退款冲回后额度不足时，削减本店未送出的打款行。

    必须在退款结算的事务内调用（不自带事务）。按开单先后从新到旧削减，
    削到够为止；仍不够则全部减至零。已送出的指令金额永不改变，
    已削减的金额以后也不会因新款自动恢复。
    """
    balance = _balance(conn, store_id)
    shortage = -balance
    if shortage <= 0:
        return
    rows = conn.execute(
        "SELECT pl.payout_id, pl.amount_cents "
        "FROM payout_lines pl JOIN payouts p ON p.payout_id = pl.payout_id "
        "WHERE pl.store_id = ? AND p.status = ? AND pl.amount_cents > 0 "
        "ORDER BY p.rowid DESC",
        (store_id, PAYOUT_DRAFT),
    ).fetchall()
    for row in rows:
        if shortage <= 0:
            break
        cut = min(shortage, row["amount_cents"])
        conn.execute(
            "UPDATE payout_lines SET amount_cents = amount_cents - ? "
            "WHERE payout_id = ? AND store_id = ?",
            (cut, row["payout_id"], store_id),
        )
        shortage -= cut


# ---------------------------------------------------------------- 序列化


def _line_out(
    payout_id: str,
    payout_status: str,
    row: sqlite3.Row,
    instruction: sqlite3.Row | None,
) -> PayoutLineOut:
    return PayoutLineOut(
        payout_id=payout_id,
        payout_status=payout_status,
        store_id=row["store_id"],
        requested_cents=row["requested_cents"],
        amount_cents=row["amount_cents"],
        instruction_id=instruction["instruction_id"] if instruction else None,
        line_no=instruction["line_no"] if instruction else None,
        bank_result=instruction["result"] if instruction else None,
    )


def _payout_out(conn: sqlite3.Connection, payout: sqlite3.Row) -> PayoutOut:
    with _read_snapshot(conn):
        line_rows = conn.execute(
            "SELECT * FROM payout_lines WHERE payout_id = ? ORDER BY store_id",
            (payout["payout_id"],),
        ).fetchall()
        ins_rows = conn.execute(
            "SELECT * FROM bank_instructions WHERE payout_id = ?",
            (payout["payout_id"],),
        ).fetchall()
    ins_by_store = {r["store_id"]: r for r in ins_rows}
    lines = [
        _line_out(payout["payout_id"], payout["status"], r, ins_by_store.get(r["store_id"]))
        for r in line_rows
    ]
    return PayoutOut(
        payout_id=payout["payout_id"],
        status=payout["status"],
        created_at=payout["created_at"],
        sent_at=payout["sent_at"],
        cancelled_at=payout["cancelled_at"],
        total_requested_cents=sum(l.requested_cents for l in lines),
        total_amount_cents=sum(l.amount_cents for l in lines),
        lines=lines,
    )


def _store_line_out(
    conn: sqlite3.Connection, payout: sqlite3.Row, line: sqlite3.Row
) -> StorePayoutLineOut:
    ins = conn.execute(
        "SELECT * FROM bank_instructions WHERE payout_id = ? AND store_id = ?",
        (payout["payout_id"], line["store_id"]),
    ).fetchone()
    return StorePayoutLineOut(
        payout_id=payout["payout_id"],
        payout_status=payout["status"],
        store_id=line["store_id"],
        requested_cents=line["requested_cents"],
        amount_cents=line["amount_cents"],
        instruction_id=ins["instruction_id"] if ins else None,
        line_no=ins["line_no"] if ins else None,
        bank_result=ins["result"] if ins else None,
        created_at=payout["created_at"],
        sent_at=payout["sent_at"],
    )


# ---------------------------------------------------------------- 开单 / 撤销


def _fingerprint(payload: PayoutCreateIn) -> str:
    """开单内容规范化摘要：同一单号同内容重试可命中幂等分支。"""
    canonical = json.dumps(
        sorted([line.store_id, line.amount_cents] for line in payload.lines),
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def create_payout(conn: sqlite3.Connection, payload: PayoutCreateIn) -> PayoutOut:
    fingerprint = _fingerprint(payload)

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM payouts WHERE payout_id = ?", (payload.payout_id,)
        ).fetchone()
        if existing is not None:
            if existing["fingerprint"] != fingerprint:
                raise ConflictError(
                    "payout_content_conflict",
                    "同一打款单号已存在且开单内容不同，拒绝覆盖",
                )
            conn.commit()
            return _payout_out(conn, existing)

        known = {
            r["store_id"]
            for r in conn.execute(
                "SELECT store_id FROM stores WHERE store_id IN "
                f"({','.join('?' for _ in payload.lines)})",
                tuple(line.store_id for line in payload.lines),
            ).fetchall()
        }
        missing = [line.store_id for line in payload.lines if line.store_id not in known]
        if missing:
            raise NotFoundError(f"门店不存在: {sorted(missing)}")

        # 每行都要在本店当前可再安排额之内，任何一行超出则整单不成立
        for line in payload.lines:
            available = max(0, _balance(conn, line.store_id))
            if line.amount_cents > available:
                raise BusinessError(
                    "insufficient_available",
                    f"门店 {line.store_id} 申请 {line.amount_cents} 分，"
                    f"超出可再安排额 {available} 分",
                )

        conn.execute(
            "INSERT INTO payouts(payout_id, status, fingerprint) VALUES (?, ?, ?)",
            (payload.payout_id, PAYOUT_DRAFT, fingerprint),
        )
        conn.executemany(
            "INSERT INTO payout_lines(payout_id, store_id, requested_cents, amount_cents) "
            "VALUES (?, ?, ?, ?)",
            [
                (payload.payout_id, line.store_id, line.amount_cents, line.amount_cents)
                for line in payload.lines
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    payout = conn.execute(
        "SELECT * FROM payouts WHERE payout_id = ?", (payload.payout_id,)
    ).fetchone()
    return _payout_out(conn, payout)


def _get_payout(conn: sqlite3.Connection, payout_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM payouts WHERE payout_id = ?", (payout_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"打款单不存在: {payout_id}")
    return row


def cancel_payout(conn: sqlite3.Connection, payout_id: str) -> PayoutOut:
    conn.execute("BEGIN IMMEDIATE")
    try:
        payout = _get_payout(conn, payout_id)
        if payout["status"] == PAYOUT_SENT:
            raise ConflictError("payout_already_sent", "打款单已送银行，不能撤销")
        if payout["status"] == PAYOUT_DRAFT:
            conn.execute(
                "UPDATE payouts SET status = ?, cancelled_at = datetime('now') "
                "WHERE payout_id = ?",
                (PAYOUT_CANCELLED, payout_id),
            )
        # 已是 cancelled：重复撤销按幂等返回
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    payout = _get_payout(conn, payout_id)
    return _payout_out(conn, payout)


# ---------------------------------------------------------------- 送银行


def send_payout(conn: sqlite3.Connection, payout_id: str) -> PayoutOut:
    conn.execute("BEGIN IMMEDIATE")
    try:
        payout = _get_payout(conn, payout_id)
        if payout["status"] == PAYOUT_CANCELLED:
            raise ConflictError("payout_cancelled", "打款单已撤销，不能送出")
        if payout["status"] == PAYOUT_SENT:
            # 重试同一送出请求：返回同一批不可变指令，不重复生成
            conn.commit()
            return _payout_out(conn, payout)

        lines = conn.execute(
            "SELECT * FROM payout_lines WHERE payout_id = ? ORDER BY store_id",
            (payout_id,),
        ).fetchall()
        nonzero = [line for line in lines if line["amount_cents"] > 0]
        if not nonzero:
            raise BusinessError("nothing_to_send", "打款单各行金额均为零，不能送出")

        # 送出瞬间定格金额；只对当时的非零行生成指令，
        # 之后即使再有退货也不可更改指令行金额。
        for line_no, line in enumerate(nonzero, start=1):
            conn.execute(
                "INSERT INTO bank_instructions(payout_id, store_id, line_no, "
                "amount_cents, result) VALUES (?, ?, ?, ?, 'pending')",
                (payout_id, line["store_id"], line_no, line["amount_cents"]),
            )
        conn.execute(
            "UPDATE payouts SET status = ?, sent_at = datetime('now') WHERE payout_id = ?",
            (PAYOUT_SENT, payout_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    payout = _get_payout(conn, payout_id)
    return _payout_out(conn, payout)


# ---------------------------------------------------------------- 银行回执


def record_receipt(
    conn: sqlite3.Connection,
    payout_id: str,
    instruction_id: int,
    result: str,
    amount_cents: int,
) -> PayoutOut:
    conn.execute("BEGIN IMMEDIATE")
    try:
        payout = _get_payout(conn, payout_id)
        instruction = conn.execute(
            "SELECT * FROM bank_instructions WHERE instruction_id = ? AND payout_id = ?",
            (instruction_id, payout_id),
        ).fetchone()
        if instruction is None:
            raise NotFoundError(f"打款单内不存在该银行指令: {instruction_id}")
        if amount_cents != instruction["amount_cents"]:
            raise BusinessError(
                "receipt_amount_mismatch",
                f"回执金额 {amount_cents} 与原指令金额 "
                f"{instruction['amount_cents']} 不一致",
            )

        if payout["status"] != PAYOUT_SENT:
            raise BusinessError("payout_not_sent", "打款单尚未送银行，不能录入回执")

        # 同一指令行只接受一份回执：同结果同金额幂等，矛盾则拒绝
        previous = conn.execute(
            "SELECT * FROM bank_receipts WHERE instruction_id = ?",
            (instruction_id,),
        ).fetchone()
        resolved = instruction["result"] != "pending"
        if previous is not None or resolved:
            same = (
                previous is not None
                and previous["result"] == result
                and previous["amount_cents"] == amount_cents
                and instruction["result"] == result
            )
            if same:
                conn.commit()
                return _payout_out(conn, payout)
            raise ConflictError(
                "receipt_conflict",
                "该银行指令行已核销为另一结果/金额，矛盾回执被拒绝",
            )

        conn.execute(
            "INSERT INTO bank_receipts(instruction_id, payout_id, store_id, result, "
            "amount_cents) VALUES (?, ?, ?, ?, ?)",
            (instruction_id, payout_id, instruction["store_id"], result, amount_cents),
        )
        # 到账才扣钱；失败只释放在途占用（occupancy 由 pending 状态自然消失）
        conn.execute(
            "UPDATE bank_instructions SET result = ?, resolved_at = datetime('now') "
            "WHERE instruction_id = ?",
            (result, instruction_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    payout = _get_payout(conn, payout_id)
    return _payout_out(conn, payout)


# ---------------------------------------------------------------- 查询


def get_payout(conn: sqlite3.Connection, payout_id: str) -> PayoutOut:
    return _payout_out(conn, _get_payout(conn, payout_id))


def list_payouts(conn: sqlite3.Connection) -> list[PayoutOut]:
    with _read_snapshot(conn):
        rows = conn.execute("SELECT * FROM payouts ORDER BY rowid").fetchall()
        return [_payout_out(conn, r) for r in rows]


def list_store_payout_lines(conn: sqlite3.Connection, store_id: str) -> list[StorePayoutLineOut]:
    """门店视角：只返回本店那一行，绝不包含他店金额。"""
    with _read_snapshot(conn):
        payouts = conn.execute("SELECT * FROM payouts ORDER BY rowid").fetchall()
        out: list[StorePayoutLineOut] = []
        for payout in payouts:
            line = conn.execute(
                "SELECT * FROM payout_lines WHERE payout_id = ? AND store_id = ?",
                (payout["payout_id"], store_id),
            ).fetchone()
            if line is not None:
                out.append(_store_line_out(conn, payout, line))
    return out


def get_store_payout_line(
    conn: sqlite3.Connection, store_id: str, payout_id: str
) -> StorePayoutLineOut:
    payout = _get_payout(conn, payout_id)
    line = conn.execute(
        "SELECT * FROM payout_lines WHERE payout_id = ? AND store_id = ?",
        (payout_id, store_id),
    ).fetchone()
    if line is None:
        # 本店不在该单上：统一 404，不泄露其他门店行
        raise NotFoundError(f"本店在该打款单上无打款行: {payout_id}")
    return _store_line_out(conn, payout, line)


def list_store_accounts(conn: sqlite3.Connection, store_ids: Iterable[str]) -> list[StoreAccountOut]:
    return [store_account(conn, sid) for sid in store_ids]
