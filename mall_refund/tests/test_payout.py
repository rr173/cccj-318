"""商户打款端到端测试：额度、开单、削减、送出、回执、幂等与并发。

运行：
    cd mall_refund && ../.venv/bin/python -m pytest tests/ -v
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

MALL_HEADERS = {"X-Mall-Key": "test-mall-key"}
S1_HEADERS = {"X-Store-Key": "store-S01-key"}
S2_HEADERS = {"X-Store-Key": "store-S02-key"}


@pytest.fixture(scope="session")
def client() -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_tables(client: TestClient) -> None:
    """每个打款用例前清空业务数据，使额度从零开始互不影响。"""
    from app.db import get_connection

    conn = get_connection()
    conn.execute("BEGIN IMMEDIATE")
    for table in (
        "bank_receipts", "bank_instructions", "payout_lines", "payouts",
        "refund_items", "refunds", "return_confirmations", "order_items", "orders",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers


def create_order(client, order_id, items, threshold=0, discount=0) -> dict:
    resp = client.post(
        "/mall/orders",
        headers=MALL_HEADERS,
        json={
            "order_id": order_id,
            "threshold_cents": threshold,
            "discount_cents": discount,
            "items": items,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def pay(client, order_id, amount) -> int:
    return client.post(
        f"/mall/orders/{order_id}/payment",
        headers=MALL_HEADERS,
        json={"paid_cents": amount},
    ).status_code


def confirm(client, headers, item_id) -> int:
    return client.post(f"/store/items/{item_id}/confirm", headers=headers).status_code


def refund(client, order_id, item_ids):
    return client.post(
        f"/mall/orders/{order_id}/refunds",
        headers=MALL_HEADERS,
        json={"item_ids": item_ids},
    )


def account(client, store_id) -> dict:
    r = client.get(f"/mall/stores/{store_id}/account", headers=MALL_HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def open_payout(client, payout_id, lines, expect=201):
    r = client.post(
        "/mall/payouts",
        headers=MALL_HEADERS,
        json={
            "payout_id": payout_id,
            "lines": [
                {"store_id": sid, "amount_cents": amt} for sid, amt in lines
            ],
        },
    )
    assert r.status_code == expect, r.text
    return r


def open_lines(client, payout_id, lines):
    return open_payout(client, payout_id, lines)


def test_receipt_before_send_rejected(client: TestClient) -> None:
    create_order(
        client, "P20", [{"item_id": "P20-A", "store_id": "S01", "name": "a", "price_cents": 500}]
    )
    assert pay(client, "P20", 500) == 200
    open_payout(client, "P20", [("S01", 500)])
    # 未送出没有指令行，任何回执号都是 404
    receipt(client, "P20", 1, "arrived", 500, expect=404)
    assert account(client, "S01")["arrived_cents"] == 0



def cancel(client, payout_id, expect=200):
    r = client.post(f"/mall/payouts/{payout_id}/cancel", headers=MALL_HEADERS)
    assert r.status_code == expect, r.text
    return r


def send(client, payout_id, expect=200):
    r = client.post(f"/mall/payouts/{payout_id}/send", headers=MALL_HEADERS)
    assert r.status_code == expect, r.text
    return r


def receipt(client, payout_id, instruction_id, result, amount, expect=200):
    r = client.post(
        f"/mall/payouts/{payout_id}/instructions/{instruction_id}/receipt",
        headers=MALL_HEADERS,
        json={"result": result, "amount_cents": amount},
    )
    assert r.status_code == expect, r.text
    return r


def line_by_store(payout: dict, store_id: str) -> dict:
    for line in payout["lines"]:
        if line["store_id"] == store_id:
            return line
    raise AssertionError(f"no line for {store_id}")


# ---------------------------------------------------------------- 额度


def test_accrual_only_after_payment_and_refund_chargeback(client: TestClient) -> None:
    create_order(
        client, "P1", [
            {"item_id": "P1-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P1-B", "store_id": "S01", "name": "b", "price_cents": 2000},
        ],
    )
    # 未收款：未登记首次收款前不计应付款
    assert account(client, "S01")["accrued_cents"] == 0
    assert account(client, "S01")["available_cents"] == 0

    assert pay(client, "P1", 5000) == 200
    acc = account(client, "S01")
    assert acc["accrued_cents"] == 5000
    assert acc["available_cents"] == 5000

    # 仅验收不冲回
    assert confirm(client, S1_HEADERS, "P1-A") == 201
    assert account(client, "S01")["accrued_cents"] == 5000

    # 退款结算后退件按冻结结算额冲回
    r = refund(client, "P1", ["P1-A"])
    assert r.status_code == 201
    acc = account(client, "S01")
    assert acc["accrued_cents"] == 2000
    assert acc["available_cents"] == 2000


def test_payout_line_must_fit_available_or_whole_order_rejected(client: TestClient) -> None:
    open_payout(client, "P2-BAD", [("S01", 10)], expect=400)  # 无款可打
    assert client.get("/mall/payouts/P2-BAD", headers=MALL_HEADERS).status_code == 404

    create_order(
        client, "P2", [
            {"item_id": "P2-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P2-B", "store_id": "S02", "name": "b", "price_cents": 2000},
        ],
    )
    assert pay(client, "P2", 5000) == 200

    # S02 只有 2000，任一行超出则整单不成立
    open_payout(
        client, "P2-B", [("S01", 1000), ("S02", 2001)], expect=400
    )
    assert client.get("/mall/payouts/P2-B", headers=MALL_HEADERS).status_code == 404
    assert account(client, "S01")["draft_hold_cents"] == 0

    ok = open_payout(client, "P2", [("S01", 1000), ("S02", 2000)]).json()
    assert ok["status"] == "draft"
    assert ok["total_requested_cents"] == 3000
    assert line_by_store(ok, "S01")["requested_cents"] == 1000

    assert account(client, "S01")["draft_hold_cents"] == 1000
    assert account(client, "S01")["available_cents"] == 2000
    assert account(client, "S02")["available_cents"] == 0


def test_zero_or_negative_amounts_rejected(client: TestClient) -> None:
    r = client.post(
        "/mall/payouts",
        headers=MALL_HEADERS,
        json={"payout_id": "P2-Z", "lines": [{"store_id": "S01", "amount_cents": 0}]},
    )
    assert r.status_code == 422
    r = client.post(
        "/mall/payouts",
        headers=MALL_HEADERS,
        json={"payout_id": "P2-N", "lines": [{"store_id": "S01", "amount_cents": -5}]},
    )
    assert r.status_code == 422
    r = client.post(
        "/mall/payouts",
        headers=MALL_HEADERS,
        json={"payout_id": "P2-D", "lines": [
            {"store_id": "S01", "amount_cents": 100},
            {"store_id": "S01", "amount_cents": 100},
        ]},
    )
    assert r.status_code == 422  # 同店两行


def test_insufficient_available_is_independent_per_store(client: TestClient) -> None:
    create_order(
        client, "P3", [
            {"item_id": "P3-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P3-B", "store_id": "S02", "name": "b", "price_cents": 3000},
        ],
    )
    assert pay(client, "P3", 6000) == 200
    open_payout(client, "P3-1", [("S01", 3000)])
    # S01 已无可再安排，不能拿 S02 的额度补
    open_payout(client, "P3-2", [("S01", 1), ("S02", 1000)], expect=400)
    open_payout(client, "P3-2", [("S02", 3000)])


# ---------------------------------------------------------------- 撤销与重试


def test_cancel_only_before_send_and_releases_hold(client: TestClient) -> None:
    create_order(
        client, "P4", [{"item_id": "P4-A", "store_id": "S01", "name": "a", "price_cents": 4000}]
    )
    assert pay(client, "P4", 4000) == 200
    open_payout(client, "P4", [("S01", 4000)])
    assert account(client, "S01")["available_cents"] == 0

    body = cancel(client, "P4").json()
    assert body["status"] == "cancelled"
    assert account(client, "S01")["available_cents"] == 4000
    assert account(client, "S01")["draft_hold_cents"] == 0
    # 已撤销不能再送
    send(client, "P4", expect=409)
    # 重复撤销幂等
    cancel(client, "P4")

    # 撤销后可重新开单
    open_payout(client, "P4-NEW", [("S01", 4000)])


def test_send_and_cancel_after_send_rejected(client: TestClient) -> None:
    create_order(
        client, "P5", [{"item_id": "P5-A", "store_id": "S01", "name": "a", "price_cents": 5000}]
    )
    assert pay(client, "P5", 5000) == 200
    open_payout(client, "P5", [("S01", 5000)])
    sent = send(client, "P5").json()
    assert sent["status"] == "sent"
    assert line_by_store(sent, "S01")["bank_result"] == "pending"
    assert line_by_store(sent, "S01")["instruction_id"] is not None
    cancel(client, "P5", expect=409)
    assert account(client, "S01")["in_transit_cents"] == 5000
    assert account(client, "S01")["available_cents"] == 0


def test_send_with_all_zero_lines_rejected(client: TestClient) -> None:
    create_order(
        client, "P6", [{"item_id": "P6-A", "store_id": "S01", "name": "a", "price_cents": 100}]
    )
    assert pay(client, "P6", 100) == 200
    open_payout(client, "P6", [("S01", 100)])
    # 退款把唯一一行削到 0
    confirm(client, S1_HEADERS, "P6-A")
    assert refund(client, "P6", ["P6-A"]).status_code == 201
    line = client.get("/mall/payouts/P6", headers=MALL_HEADERS).json()["lines"][0]
    assert line["requested_cents"] == 100 and line["amount_cents"] == 0
    send(client, "P6", expect=400)
    r = open_payout(client, "P6-Z", [("S01", 1)], expect=400)
    assert r.json()["error"]["code"] == "insufficient_available"


# ---------------------------------------------------------------- 退款削减


def test_refund_trims_draft_lines_newest_first_and_never_restores(client: TestClient) -> None:
    create_order(
        client, "P7", [
            {"item_id": "P7-A", "store_id": "S01", "name": "a", "price_cents": 2000},
            {"item_id": "P7-B", "store_id": "S01", "name": "b", "price_cents": 2000},
            {"item_id": "P7-C", "store_id": "S01", "name": "c", "price_cents": 2000},
        ],
    )
    assert pay(client, "P7", 6000) == 200
    open_payout(client, "P7-1", [("S01", 1000)])   # 较早
    open_payout(client, "P7-2", [("S01", 2000)])   # 较新
    open_payout(client, "P7-3", [("S01", 3000)])   # 最新
    assert account(client, "S01")["available_cents"] == 0

    # 退 A(2000)：应付款 4000，占用 6000，短缺 2000 → 最新 3000 只削 2000 到 1000
    confirm(client, S1_HEADERS, "P7-A")
    assert refund(client, "P7", ["P7-A"]).status_code == 201
    assert line_by_store(
        client.get("/mall/payouts/P7-3", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000
    assert line_by_store(
        client.get("/mall/payouts/P7-2", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 2000
    assert line_by_store(
        client.get("/mall/payouts/P7-1", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000
    acc = account(client, "S01")
    assert acc["accrued_cents"] == 4000
    assert acc["draft_hold_cents"] == 4000
    assert acc["available_cents"] == 0

    # 再退 B(2000)：应付款 2000，占用 4000，短缺 2000
    # 最新剩 1000 归零，次新 2000 削到 1000，最早 1000 不动
    confirm(client, S1_HEADERS, "P7-B")
    assert refund(client, "P7", ["P7-B"]).status_code == 201
    assert line_by_store(
        client.get("/mall/payouts/P7-3", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 0
    assert line_by_store(
        client.get("/mall/payouts/P7-2", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000
    assert line_by_store(
        client.get("/mall/payouts/P7-1", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000

    # 新订单入账不会自动恢复已削减金额
    create_order(
        client, "P7-TOPUP", [
            {"item_id": "P7-TOP-A", "store_id": "S01", "name": "x", "price_cents": 5000}
        ],
    )
    assert pay(client, "P7-TOPUP", 5000) == 200
    assert account(client, "S01")["available_cents"] == 5000
    assert line_by_store(
        client.get("/mall/payouts/P7-1", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000
    assert line_by_store(
        client.get("/mall/payouts/P7-2", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 1000  # 仍是 1000，未恢复
    assert line_by_store(
        client.get("/mall/payouts/P7-3", headers=MALL_HEADERS).json(), "S01"
    )["amount_cents"] == 0


def test_refund_trim_does_not_cross_stores(client: TestClient) -> None:
    create_order(
        client, "P8", [
            {"item_id": "P8-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P8-B", "store_id": "S02", "name": "b", "price_cents": 3000},
        ],
    )
    assert pay(client, "P8", 6000) == 200
    open_payout(client, "P8", [("S01", 3000), ("S02", 3000)])
    confirm(client, S2_HEADERS, "P8-B")
    assert refund(client, "P8", ["P8-B"]).status_code == 201

    # S02 被削到 0，S01 原样不动
    p = client.get("/mall/payouts/P8", headers=MALL_HEADERS).json()
    assert line_by_store(p, "S02")["amount_cents"] == 0
    assert line_by_store(p, "S01")["amount_cents"] == 3000
    assert account(client, "S01")["draft_hold_cents"] == 3000
    assert account(client, "S02")["draft_hold_cents"] == 0


def test_refund_on_sent_payout_does_not_change_instruction(client: TestClient) -> None:
    create_order(
        client, "P9", [
            {"item_id": "P9-A", "store_id": "S01", "name": "a", "price_cents": 4000},
            {"item_id": "P9-B", "store_id": "S01", "name": "b", "price_cents": 2000},
        ],
    )
    assert pay(client, "P9", 6000) == 200
    open_payout(client, "P9", [("S01", 6000)])
    sent = send(client, "P9").json()
    ins_id = line_by_store(sent, "S01")["instruction_id"]
    ins_amount = line_by_store(sent, "S01")["amount_cents"]
    assert ins_amount == 6000

    confirm(client, S1_HEADERS, "P9-A")
    assert refund(client, "P9", ["P9-A"]).status_code == 201
    p = client.get("/mall/payouts/P9", headers=MALL_HEADERS).json()
    assert p["status"] == "sent"
    assert line_by_store(p, "S01")["amount_cents"] == 6000  # 指令金额不改
    assert line_by_store(p, "S01")["instruction_id"] == ins_id

    # 余额 2000 - 在途 6000 = -4000，本店欠额 4000
    acc = account(client, "S01")
    assert acc["owed_cents"] == 4000
    assert acc["available_cents"] == 0

    # 到账 6000 后欠额变成 10000？不：应付款 2000，已到账 6000 → 欠 4000 不变
    assert receipt(client, "P9", ins_id, "arrived", 6000).status_code == 200
    acc = account(client, "S01")
    assert acc["arrived_cents"] == 6000
    assert acc["owed_cents"] == 4000

    # 后续订单入账 5000 冲抵欠额，剩 1000 可再安排
    create_order(
        client, "P9-TOP", [
            {"item_id": "P9-TOP-A", "store_id": "S01", "name": "x", "price_cents": 5000}
        ],
    )
    assert pay(client, "P9-TOP", 5000) == 200
    acc = account(client, "S01")
    assert acc["owed_cents"] == 0
    assert acc["available_cents"] == 1000


# ---------------------------------------------------------------- 回执


def test_receipt_states_and_repeat(client: TestClient) -> None:
    create_order(
        client, "P10", [
            {"item_id": "P10-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P10-B", "store_id": "S02", "name": "b", "price_cents": 3000},
        ],
    )
    assert pay(client, "P10", 6000) == 200
    open_payout(client, "P10", [("S01", 3000), ("S02", 3000)])
    sent = send(client, "P10").json()
    i1 = line_by_store(sent, "S01")["instruction_id"]
    i2 = line_by_store(sent, "S02")["instruction_id"]

    # 金额必须与原指令一致
    receipt(client, "P10", i1, "arrived", 2999, expect=400)

    # S01 到账，S02 失败：到账才扣钱，失败释放在途
    p = receipt(client, "P10", i1, "arrived", 3000).json()
    assert line_by_store(p, "S01")["bank_result"] == "arrived"
    p = receipt(client, "P10", i2, "failed", 3000).json()
    assert line_by_store(p, "S02")["bank_result"] == "failed"

    assert account(client, "S01")["arrived_cents"] == 3000
    assert account(client, "S01")["available_cents"] == 0
    assert account(client, "S02")["arrived_cents"] == 0
    assert account(client, "S02")["in_transit_cents"] == 0
    assert account(client, "S02")["available_cents"] == 3000

    # 同一回执重试：幂等，不重复扣钱
    receipt(client, "P10", i1, "arrived", 3000)
    assert account(client, "S01")["arrived_cents"] == 3000
    receipt(client, "P10", i2, "failed", 3000)
    assert account(client, "S02")["in_transit_cents"] == 0

    # 矛盾回执：同一行改报另一结果或另一金额
    receipt(client, "P10", i1, "failed", 3000, expect=409)
    receipt(client, "P10", i1, "arrived", 1000, expect=400)  # 金额先校验
    receipt(client, "P10", i2, "arrived", 3000, expect=409)

    # 不存在的指令 / 别的单号的指令
    receipt(client, "P10", 99999, "arrived", 3000, expect=404)


def test_failed_receipt_does_not_erase_later_chargeback(client: TestClient) -> None:
    create_order(
        client, "P11", [
            {"item_id": "P11-A", "store_id": "S01", "name": "a", "price_cents": 5000},
            {"item_id": "P11-B", "store_id": "S01", "name": "b", "price_cents": 3000},
        ],
    )
    assert pay(client, "P11", 8000) == 200
    open_payout(client, "P11", [("S01", 5000)])
    sent = send(client, "P11").json()
    ins = line_by_store(sent, "S01")["instruction_id"]

    confirm(client, S1_HEADERS, "P11-A")
    assert refund(client, "P11", ["P11-A"]).status_code == 201
    # 退款后：应付款 3000，在途 5000 → 欠 2000
    assert account(client, "S01")["owed_cents"] == 2000

    receipt(client, "P11", ins, "failed", 5000)
    # 失败只释放在途占用，不把冲回当作没发生：应付款仍是 3000
    acc = account(client, "S01")
    assert acc["in_transit_cents"] == 0
    assert acc["accrued_cents"] == 3000
    assert acc["available_cents"] == 3000
    assert acc["owed_cents"] == 0


# ---------------------------------------------------------------- 幂等与冲突


def test_create_payout_retry_is_idempotent(client: TestClient) -> None:
    create_order(
        client, "P12", [{"item_id": "P12-A", "store_id": "S01", "name": "a", "price_cents": 4000}]
    )
    assert pay(client, "P12", 4000) == 200
    open_payout(client, "P12", [("S01", 4000)])
    # 同一单号同内容重试：不重复占款
    open_payout(client, "P12", [("S01", 4000)])
    assert account(client, "S01")["draft_hold_cents"] == 4000
    assert len(list_payouts := client.get("/mall/payouts", headers=MALL_HEADERS).json())
    assert any(p["payout_id"] == "P12" for p in list_payouts)
    # 同一单号不同内容拒绝
    open_payout(client, "P12", [("S01", 3000)], expect=409)


def test_send_retry_is_idempotent(client: TestClient) -> None:
    create_order(
        client, "P13", [{"item_id": "P13-A", "store_id": "S01", "name": "a", "price_cents": 2000}]
    )
    assert pay(client, "P13", 2000) == 200
    open_payout(client, "P13", [("S01", 2000)])
    first = send(client, "P13").json()
    ins = line_by_store(first, "S01")["instruction_id"]
    second = send(client, "P13").json()
    assert line_by_store(first, "S01")["instruction_id"] == ins
    assert line_by_store(second, "S01")["instruction_id"] == ins
    # 只有一条指令行
    rows = client.get("/mall/payouts/P13", headers=MALL_HEADERS).json()["lines"]
    assert len(rows) == 1


def test_new_payout_must_recheck_limit_not_reuse_old_instruction(client: TestClient) -> None:
    create_order(
        client, "P14", [{"item_id": "P14-A", "store_id": "S01", "name": "a", "price_cents": 3000}]
    )
    assert pay(client, "P14", 3000) == 200
    open_payout(client, "P14-1", [("S01", 3000)])
    send(client, "P14-1")
    # 在途已占满，新的开单必须重新检查额度
    open_payout(client, "P14-2", [("S01", 1000)], expect=400)
    open_payout(client, "P14-2", [("S02", 1000)], expect=400)  # S02 无款


# ---------------------------------------------------------------- 门店视图


def test_store_sees_only_own_line_and_account(client: TestClient) -> None:
    create_order(
        client, "P15", [
            {"item_id": "P15-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P15-B", "store_id": "S02", "name": "b", "price_cents": 2000},
        ],
    )
    assert pay(client, "P15", 5000) == 200
    open_payout(client, "P15", [("S01", 3000), ("S02", 2000)])

    rows = client.get("/store/payouts", headers=S1_HEADERS).json()
    assert [r["store_id"] for r in rows] == ["S01"]
    assert all("S02" not in str(r) for r in rows)

    one = client.get("/store/payouts/P15", headers=S1_HEADERS).json()
    assert one["store_id"] == "S01" and one["amount_cents"] == 3000

    # 他店看本单：404，不泄露行
    assert client.get("/store/payouts/P15", headers=S2_HEADERS).status_code == 200
    create_order(
        client, "P15-X", [
            {"item_id": "P15X-A", "store_id": "S01", "name": "a", "price_cents": 100}
        ],
    )
    assert pay(client, "P15-X", 100) == 200
    open_payout(client, "P15-S1ONLY", [("S01", 100)])
    assert client.get("/store/payouts/P15-S1ONLY", headers=S2_HEADERS).status_code == 404

    acc = client.get("/store/account", headers=S1_HEADERS).json()
    assert acc["store_id"] == "S01"
    assert acc["draft_hold_cents"] == 3100

    # 无密钥
    assert client.get("/store/payouts").status_code == 401
    # 门店不能开单
    assert client.post(
        "/mall/payouts",
        headers=S1_HEADERS,
        json={"payout_id": "X", "lines": [{"store_id": "S01", "amount_cents": 1}]},
    ).status_code == 401


# ---------------------------------------------------------------- 并发


def test_concurrent_create_never_over_allocates(client: TestClient) -> None:
    """同店额度 5000，10 个线程各申请 1000：至多 5 张成功，绝不超占。"""
    import threading

    create_order(
        client, "P16", [{"item_id": "P16-A", "store_id": "S01", "name": "a", "price_cents": 5000}]
    )
    assert pay(client, "P16", 5000) == 200

    statuses: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def worker(i: int) -> None:
        barrier.wait()
        r = client.post(
            "/mall/payouts",
            headers=MALL_HEADERS,
            json={
                "payout_id": f"P16-{i}",
                "lines": [{"store_id": "S01", "amount_cents": 1000}],
            },
        )
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(statuses) == [201] * 5 + [400] * 5
    acc = account(client, "S01")
    assert acc["draft_hold_cents"] == 5000
    assert acc["available_cents"] == 0


def test_concurrent_receipt_only_credits_once(client: TestClient) -> None:
    """同一指令行 8 个线程并发到账回执：账只扣一次。"""
    import threading

    create_order(
        client, "P17", [{"item_id": "P17-A", "store_id": "S01", "name": "a", "price_cents": 5000}]
    )
    assert pay(client, "P17", 5000) == 200
    open_payout(client, "P17", [("S01", 5000)])
    sent = send(client, "P17").json()
    ins = line_by_store(sent, "S01")["instruction_id"]

    results: list[dict] = []
    statuses: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        r = client.post(
            f"/mall/payouts/P17/instructions/{ins}/receipt",
            headers=MALL_HEADERS,
            json={"result": "arrived", "amount_cents": 5000},
        )
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses == [200] * 8
    acc = account(client, "S01")
    assert acc["arrived_cents"] == 5000
    assert acc["available_cents"] == 0
    # 只有一条回执
    from app.db import get_connection

    conn = get_connection()
    n = conn.execute(
        "SELECT COUNT(*) AS c FROM bank_receipts WHERE instruction_id = ?", (ins,)
    ).fetchone()["c"]
    conn.close()
    assert n == 1


def test_concurrent_send_and_refund_keep_instruction_frozen(client: TestClient) -> None:
    """送出与退款并发：两种先后都合法，但指令金额必须等于送出那一刻的金额。"""
    import threading

    create_order(
        client, "P19", [
            {"item_id": "P19-A", "store_id": "S01", "name": "a", "price_cents": 3000},
            {"item_id": "P19-B", "store_id": "S01", "name": "b", "price_cents": 2000},
        ],
    )
    assert pay(client, "P19", 5000) == 200
    confirm(client, S1_HEADERS, "P19-A")
    open_payout(client, "P19", [("S01", 5000)])

    errors: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def sender() -> None:
        barrier.wait()
        r = client.post("/mall/payouts/P19/send", headers=MALL_HEADERS)
        with lock:
            errors.append(r.status_code)

    def refunder() -> None:
        barrier.wait()
        r = refund(client, "P19", ["P19-A"])
        with lock:
            errors.append(r.status_code)

    t1 = threading.Thread(target=sender)
    t2 = threading.Thread(target=refunder)
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert 200 in errors and 201 in errors

    p = client.get("/mall/payouts/P19", headers=MALL_HEADERS).json()
    line = line_by_store(p, "S01")
    assert p["status"] == "sent"
    assert line["instruction_id"] is not None
    # 指令金额只能是送出那一刻的定格值，三种实际先后都合法：
    #   先冲回再送前已削到 2000 → 2000；先冲回、尚未削减时送 → 3000；先送后冲回 → 5000
    assert line["amount_cents"] in (2000, 3000, 5000)

    acc = account(client, "S01")
    assert acc["accrued_cents"] == 2000
    assert acc["in_transit_cents"] == line["amount_cents"]
    assert acc["owed_cents"] == max(0, line["amount_cents"] - 2000)
    assert acc["available_cents"] == 0


def test_concurrent_create_and_cancel_leave_no_half_payout(client: TestClient) -> None:
    """并发的开单与撤销：最终状态要么持有一整张草稿并占款，要么完全没有。"""
    import threading

    create_order(
        client, "P18", [
            {"item_id": "P18-A", "store_id": "S01", "name": "a", "price_cents": 2000},
            {"item_id": "P18-B", "store_id": "S02", "name": "b", "price_cents": 2000},
        ],
    )
    assert pay(client, "P18", 4000) == 200

    barrier = threading.Barrier(2)

    def opener() -> None:
        barrier.wait()
        open_payout(client, "P18", [("S01", 2000), ("S02", 2000)], expect=201)

    def canceller() -> None:
        barrier.wait()
        # 可能先于或晚于开单：两种结果都合法，不能是 500
        client.post("/mall/payouts/P18/cancel", headers=MALL_HEADERS)

    t1 = threading.Thread(target=opener)
    t2 = threading.Thread(target=canceller)
    t1.start(); t2.start()
    t1.join(); t2.join()

    p = client.get("/mall/payouts/P18", headers=MALL_HEADERS).json()
    assert p["status"] in ("draft", "cancelled")
    if p["status"] == "draft":
        assert line_by_store(p, "S01")["amount_cents"] == 2000
        assert line_by_store(p, "S02")["amount_cents"] == 2000
        assert account(client, "S01")["draft_hold_cents"] == 2000
    else:
        assert account(client, "S01")["draft_hold_cents"] == 0
