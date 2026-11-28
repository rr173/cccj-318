"""到店提货预约端到端测试：报量、可行性匹配、固定、备妥、撤销、失效、成交与并发。

运行：
    cd mall_refund && .venv/bin/python -m pytest tests/test_reservation.py -v
"""

from __future__ import annotations

import datetime as dt
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app

MALL_HEADERS = {"X-Mall-Key": "test-mall-key"}
S1_HEADERS = {"X-Store-Key": "store-S01-key"}
S2_HEADERS = {"X-Store-Key": "store-S02-key"}
S1, S2 = "S01", "S02"


@pytest.fixture(scope="module")
def client() -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_tables(client: TestClient) -> None:
    """每个用例前清空全部业务表，预约用例互不影响。"""
    from app.db import get_connection

    conn = get_connection()
    conn.execute("BEGIN IMMEDIATE")
    for table in (
        "transfer_op_lines", "transfer_ops", "transfer_lines", "transfers",
        "reservation_item_stores", "reservation_items", "reservations",
        "store_inventory", "skus",
        "bank_receipts", "bank_instructions", "payout_lines", "payouts",
        "refund_items", "refunds", "return_confirmations", "order_items", "orders",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers


def utc_later(seconds: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()


def make_sku(client: TestClient, sku_id: str, name: str, price: int) -> None:
    r = client.post(
        f"/mall/skus/{sku_id}", headers=MALL_HEADERS,
        json={"name": name, "price_cents": price},
    )
    assert r.status_code == 201, r.text


def report(client: TestClient, headers: dict, store_id: str, lines: list[tuple[str, int]],
           expect: int = 200):
    r = client.put(
        "/store/inventory", headers=headers,
        json={"lines": [{"sku_id": s, "unsold_count": n} for s, n in lines]},
    )
    assert r.status_code == expect, r.text
    return r


def inventory_map(client: TestClient) -> dict[tuple[str, str], int]:
    rows = client.get("/mall/inventory", headers=MALL_HEADERS).json()
    return {(r["store_id"], r["sku_id"]): r["unsold_count"] for r in rows}


def create_reservation(client: TestClient, reservation_id: str, items: list[dict],
                       expires_in: int = 3600, threshold: int = 0, discount: int = 0,
                       expect: int = 201):
    body = {
        "reservation_id": reservation_id,
        "expires_at": utc_later(expires_in),
        "threshold_cents": threshold,
        "discount_cents": discount,
        "items": items,
    }
    r = client.post("/mall/reservations", headers=MALL_HEADERS, json=body)
    assert r.status_code == expect, r.text
    return r, body


def get_rv(client: TestClient, rid: str) -> dict:
    r = client.get(f"/mall/reservations/{rid}", headers=MALL_HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def fix(client: TestClient, rid: str, assignments: list[dict] | None = None,
        expect: int = 200):
    body = {} if assignments is None else {"assignments": assignments}
    r = client.post(f"/mall/reservations/{rid}/fix", headers=MALL_HEADERS, json=body)
    assert r.status_code == expect, r.text
    return r


def ready(client: TestClient, headers: dict, rid: str, line_no: int, expect: int = 200):
    r = client.post(
        f"/store/reservations/{rid}/items/{line_no}/ready", headers=headers
    )
    assert r.status_code == expect, r.text
    return r


def complete(client: TestClient, rid: str, amount: int, expect: int = 200):
    r = client.post(
        f"/mall/reservations/{rid}/complete", headers=MALL_HEADERS,
        json={"paid_cents": amount},
    )
    assert r.status_code == expect, r.text
    return r


# ---------------------------------------------------------------- SKU 与报量


def test_sku_price_change_does_not_affect_frozen_reservation(client: TestClient) -> None:
    make_sku(client, "K1", "旧名", 1000)
    report(client, S1_HEADERS, S1, [("K1", 5)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    rv = get_rv(client, "RV1")
    assert all(i["name"] == "旧名" and i["price_cents"] == 1000 for i in rv["items"])

    # 改名改价只影响之后的新预约
    r = client.put("/mall/skus/K1", headers=MALL_HEADERS,
                   json={"name": "新名", "price_cents": 1500})
    assert r.status_code == 200 and r.json()["price_cents"] == 1500
    rv = get_rv(client, "RV1")
    assert all(i["name"] == "旧名" and i["price_cents"] == 1000 for i in rv["items"])
    assert rv["original_total"] == 2000 and rv["payable_cents"] == 2000

    create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    rv2 = get_rv(client, "RV2")
    assert rv2["items"][0]["name"] == "新名" and rv2["items"][0]["price_cents"] == 1500


def test_duplicate_sku_rejected_and_float_rejected(client: TestClient) -> None:
    make_sku(client, "K1", "a", 100)
    r = client.post("/mall/skus/K1", headers=MALL_HEADERS,
                    json={"name": "b", "price_cents": 200})
    assert r.status_code == 409
    # 金额必须是严格整数：布尔/浮点拒绝
    r = client.post("/mall/skus/K2", headers=MALL_HEADERS,
                    json={"name": "b", "price_cents": 12.5})
    assert r.status_code == 422
    r = client.post("/mall/skus/K3", headers=MALL_HEADERS,
                    json={"name": "b", "price_cents": True})
    assert r.status_code == 422


def test_inventory_cut_that_breaks_promises_rejected_atomically(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    make_sku(client, "K2", "b", 2000)
    report(client, S1_HEADERS, S1, [("K1", 2), ("K2", 3)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]},
         {"sku_id": "K2", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 整次报量不生效：K1 下调到 1 无法兑现已接受的 2 件承诺
    report(client, S1_HEADERS, S1, [("K1", 1), ("K2", 9)], expect=409)
    # 回滚后两行都维持原数（K2 也没有被改成 9）
    assert inventory_map(client) == {(S1, "K1"): 2, (S1, "K2"): 3}

    # 可行的下调生效；未上报的 SKU 维持原数
    report(client, S1_HEADERS, S1, [("K1", 2)])
    assert inventory_map(client) == {(S1, "K1"): 2, (S1, "K2"): 3}

    # 一次报量内同一 SKU 两行被拒
    r = client.put("/store/inventory", headers=S1_HEADERS,
                   json={"lines": [{"sku_id": "K1", "unsold_count": 2},
                                   {"sku_id": "K1", "unsold_count": 2}]})
    assert r.status_code == 400


# ---------------------------------------------------------------- 创建与幂等


def test_create_freezes_terms_and_rejects_infeasible(client: TestClient) -> None:
    make_sku(client, "K1", "a", 3000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    report(client, S2_HEADERS, S2, [("K1", 1)])

    # 满 5000 减 500；两件 6000，应付 5500
    r, body = create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1, S2]},
         {"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        threshold=5000, discount=500,
    )
    rv = r.json()
    assert rv["original_total"] == 6000 and rv["payable_cents"] == 5500
    assert rv["status"] == "active" and rv["order_id"] is None
    assert len(rv["items"]) == 2
    assert set(rv["items"][0]["acceptable_stores"]) == {S1, S2}

    # 总容量只有 2，第三个只接受 S1 的单位无可行匹配 → 整次请求不生效、不落库
    r2, _ = create_reservation(
        client, "RV-BAD",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        expect=409,
    )
    assert "无法同时兑现" in r2.json()["error"]["message"]
    ids = [x["reservation_id"] for x in
           client.get("/mall/reservations", headers=MALL_HEADERS).json()]
    assert ids == ["RV1"]

    # 无时区时间 / 过去失效时间被拒
    bad = dict(body, reservation_id="RV-TZ")
    bad["expires_at"] = "2026-12-01T10:00:00"
    assert client.post("/mall/reservations", headers=MALL_HEADERS, json=bad).status_code == 422
    bad2 = dict(body, reservation_id="RV-PAST")
    bad2["expires_at"] = utc_later(-10)
    assert client.post("/mall/reservations", headers=MALL_HEADERS, json=bad2).status_code == 400


def test_same_id_same_request_idempotent_no_double_hold(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    r, body = create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    assert r.status_code == 201
    # 同内容重试：200 幂等，单位行数不增加、不重复占货
    r2 = client.post("/mall/reservations", headers=MALL_HEADERS, json=body)
    assert r2.status_code == 200 and r2.json()["reservation_id"] == "RV1"
    from app.db import get_connection
    conn = get_connection()
    n = conn.execute(
        "SELECT COUNT(*) c FROM reservation_items WHERE reservation_id = 'RV1'"
    ).fetchone()["c"]
    conn.close()
    assert n == 2

    # 不同内容不能复用同一号（改失效时间，绕过模型层的满减自洽校验）
    bad = dict(body)
    bad["expires_at"] = utc_later(7200)
    assert client.post("/mall/reservations", headers=MALL_HEADERS, json=bad).status_code == 409


def test_finished_reservation_id_never_revived(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 5)])
    r, body = create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 撤销后同号重试不复活
    client.post("/mall/reservations/RV1/cancel", headers=MALL_HEADERS)
    assert client.post("/mall/reservations", headers=MALL_HEADERS, json=body).status_code == 409

    # 成交后同号也不可复用
    r2, body2 = create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    fix(client, "RV2")
    ready(client, S1_HEADERS, "RV2", 1)
    complete(client, "RV2", 1000)
    assert client.post("/mall/reservations", headers=MALL_HEADERS, json=body2).status_code == 409


# ---------------------------------------------------------------- 固定清单


def test_manual_fix_must_keep_other_reservations_feasible(client: TestClient) -> None:
    """规格核心场景：不能因某次分配碰巧占了货而拒绝本可兑现的请求。"""
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    report(client, S2_HEADERS, S2, [("K1", 1)])
    # R1 的单位接受 S1/S2；R2 的单位只接受 S1
    create_reservation(
        client, "R1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1, S2]}],
    )
    create_reservation(
        client, "R2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 手工把 R1 固定到 S1：R2 将无店可去 → 拒绝且不生效
    fix(client, "R1", [{"line_no": 1, "store_id": S1}], expect=409)
    assert get_rv(client, "R1")["items"][0]["status"] == "held"
    assert get_rv(client, "R1")["items"][0]["store_id"] is None

    # 自动固定在全局流里求解：R1 必须落到 S2，给 R2 留下 S1
    fix(client, "R1")
    assert get_rv(client, "R1")["items"][0]["store_id"] == S2
    fix(client, "R2")
    assert get_rv(client, "R2")["items"][0]["store_id"] == S1


def test_fix_rules_and_immutable_store(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    # 不可接受门店 / 不存在序号拒绝；逐件固定允许只固定部分单位
    fix(client, "RV1", [{"line_no": 1, "store_id": S2}], expect=400)
    fix(client, "RV1", [{"line_no": 9, "store_id": S1}], expect=400)
    fix(client, "RV1", [{"line_no": 1, "store_id": S1}])
    assert get_rv(client, "RV1")["items"][0]["status"] == "fixed"
    assert get_rv(client, "RV1")["items"][1]["status"] == "held"
    # 固定后不可改：异店 409，同店重试幂等，重取返回同一份清单
    fix(client, "RV1", [{"line_no": 1, "store_id": S2}], expect=409)
    r = fix(client, "RV1", [
        {"line_no": 1, "store_id": S1},
        {"line_no": 2, "store_id": S1},
    ])
    assert [(i["line_no"], i["store_id"]) for i in r.json()["items"]] == [
        (1, S1), (2, S1)
    ]


def test_partial_then_full_fix_keeps_feasibility(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    # 已固定的件再出现在 assignments 中：同店幂等，只需补全新件
    fix(client, "RV1", [{"line_no": 1, "store_id": S1}])
    assert get_rv(client, "RV1")["items"][0]["status"] == "fixed"
    fix(client, "RV1", [
        {"line_no": 1, "store_id": S1},
        {"line_no": 2, "store_id": S1},
    ])
    assert all(i["status"] == "fixed" for i in get_rv(client, "RV1")["items"])


# ---------------------------------------------------------------- 门店隔离与备妥


def test_store_sees_only_own_pick_items(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    report(client, S2_HEADERS, S2, [("K1", 1)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]},
         {"sku_id": "K1", "quantity": 1, "acceptable_stores": [S2]}],
    )
    fix(client, "RV1")
    s1 = client.get("/store/reservations", headers=S1_HEADERS).json()
    s2 = client.get("/store/reservations", headers=S2_HEADERS).json()
    assert len(s1) == 1 and s1[0]["line_no"] == 1
    assert len(s2) == 1 and s2[0]["line_no"] == 2
    # 门店视图不含可接受门店等他店信息
    assert "acceptable_stores" not in s1[0]

    # S1 不能备妥分给 S2 的件：统一 404，不泄露存在性
    ready(client, S1_HEADERS, "RV1", 2, expect=404)
    # 未固定不能备妥（held 单位不属于任何门店，门店侧统一 404）
    make_sku(client, "K2", "b", 500)
    report(client, S1_HEADERS, S1, [("K2", 1)])
    create_reservation(
        client, "RV2",
        [{"sku_id": "K2", "quantity": 1, "acceptable_stores": [S1]}],
    )
    ready(client, S1_HEADERS, "RV2", 1, expect=404)
    # 固定后即可备妥
    fix(client, "RV2")
    ready(client, S1_HEADERS, "RV2", 1)

    # 无密钥 / 错密钥拒绝
    assert client.get("/store/reservations").status_code == 401
    assert client.get("/store/reservations",
                      headers={"X-Store-Key": "wrong"}).status_code == 401


def test_ready_idempotent_and_complete_needs_all_ready(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    ready(client, S1_HEADERS, "RV1", 1)  # 重复备妥幂等
    # 只备妥一件不能成交
    complete(client, "RV1", 2000, expect=409)
    ready(client, S1_HEADERS, "RV1", 2)
    complete(client, "RV1", 2000)


# ---------------------------------------------------------------- 撤销与失效


def test_cancel_releases_stock_for_other_reservation(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 库存已被承诺占满，第二个预约不可行
    create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        expect=409,
    )
    r = client.post("/mall/reservations/RV1/cancel", headers=MALL_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    # 重复撤销幂等
    assert client.post("/mall/reservations/RV1/cancel",
                       headers=MALL_HEADERS).json()["status"] == "cancelled"
    # 释放后新预约立即可行，无需任何清理动作
    create_reservation(
        client, "RV3",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )


def test_expiry_releases_stock_instantly_even_when_fixed_or_ready(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        expires_in=2,
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    time.sleep(2.3)
    # 只读视图立即呈现 expired，不依赖清理
    assert get_rv(client, "RV1")["status"] == "expired"
    # 固定/备妥过的库存同样立即释放：新预约可创建
    create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 失效后不能再固定、备货或成交
    fix(client, "RV1", expect=409)
    ready(client, S1_HEADERS, "RV1", 1, expect=409)
    complete(client, "RV1", 1000, expect=409)
    # 门店清单不再出现失效预约
    assert client.get("/store/reservations", headers=S1_HEADERS).json() == []
    # 失效状态在随后一次写操作中被持久化（惰性标记），库存不重复扣减
    rv = get_rv(client, "RV2")
    assert rv["status"] == "active"


# ---------------------------------------------------------------- 成交


def test_complete_creates_paid_order_and_decrements_inventory(client: TestClient) -> None:
    make_sku(client, "K1", "a", 3000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    report(client, S2_HEADERS, S2, [("K1", 1)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]},
         {"sku_id": "K1", "quantity": 1, "acceptable_stores": [S2]}],
        threshold=5000, discount=500,
    )
    rv = get_rv(client, "RV1")
    assert rv["payable_cents"] == 8500  # 9000 - 500
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    ready(client, S1_HEADERS, "RV1", 2)
    ready(client, S2_HEADERS, "RV1", 3)

    # 实收与冻结应付不一致拒绝
    complete(client, "RV1", 8499, expect=400)
    complete(client, "RV1", 8500)

    # 库存一次扣减：S1 2->0，S2 1->0
    assert inventory_map(client) == {(S1, "K1"): 0, (S2, "K1"): 0}

    # 生成已收款普通联营订单，门店/名称/价格与预约相符（经核账接口校验）
    rec = client.get("/mall/orders/RO-RV1/reconciliation", headers=MALL_HEADERS).json()
    assert rec["paid_cents"] == 8500 and rec["signed_payable"] == 8500
    s1_items = client.get("/store/items", headers=S1_HEADERS).json()
    s2_items = client.get("/store/items", headers=S2_HEADERS).json()
    mine = [i for i in s1_items if i["order_id"] == "RO-RV1"]
    assert len(mine) == 2 and all(i["price_cents"] == 3000 for i in mine)
    assert len([i for i in s2_items if i["order_id"] == "RO-RV1"]) == 1

    # 成交即计入门店应付款，沿用原打款规则
    acc = client.get(f"/mall/stores/{S1}/account", headers=MALL_HEADERS).json()
    assert acc["accrued_cents"] == 6000

    # 成交后预约从门店备货清单消失、不能撤销
    assert client.get("/store/reservations", headers=S1_HEADERS).json() == []
    assert client.post("/mall/reservations/RV1/cancel",
                       headers=MALL_HEADERS).status_code == 409


def test_complete_retry_same_order_no_double_decrement(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 3)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    ready(client, S1_HEADERS, "RV1", 2)
    complete(client, "RV1", 2000)
    # 重试返回同一订单、不重复扣货
    r = complete(client, "RV1", 2000)
    assert r.json()["order_id"] == "RO-RV1"
    assert inventory_map(client) == {(S1, "K1"): 1}
    # 矛盾收款金额拒绝
    complete(client, "RV1", 2001, expect=409)
    from app.db import get_connection
    conn = get_connection()
    n_orders = conn.execute(
        "SELECT COUNT(*) c FROM orders WHERE order_id = 'RO-RV1'"
    ).fetchone()["c"]
    conn.close()
    assert n_orders == 1


def test_completed_order_follows_existing_refund_rules(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    ready(client, S1_HEADERS, "RV1", 2)
    complete(client, "RV1", 2000)

    # 走原有验收 + 退款结算链路
    item_id = "RO-RV1-1"
    assert client.post(f"/store/items/{item_id}/confirm",
                       headers=S1_HEADERS).status_code == 201
    r = client.post("/mall/orders/RO-RV1/refunds", headers=MALL_HEADERS,
                    json={"item_ids": [item_id]})
    assert r.status_code == 201, r.text
    # 退款不自动补库存：仍为 0
    assert inventory_map(client) == {(S1, "K1"): 0}
    # 核账与台账沿用原规则
    rec = client.get("/mall/orders/RO-RV1/reconciliation", headers=MALL_HEADERS).json()
    assert rec["total_customer_refunded"] == 1000


def test_direct_orders_bypass_reservation_inventory(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    # 完全不报量也能直接签单收款
    r = client.post(
        "/mall/orders", headers=MALL_HEADERS,
        json={"order_id": "D1", "threshold_cents": 0, "discount_cents": 0,
              "items": [{"item_id": "D1-A", "store_id": S1, "name": "x",
                         "price_cents": 1000}]},
    )
    assert r.status_code == 201
    assert client.post("/mall/orders/D1/payment", headers=MALL_HEADERS,
                       json={"paid_cents": 1000}).status_code == 200
    assert inventory_map(client) == {}


# ---------------------------------------------------------------- 并发


def test_concurrent_reservations_never_over_commit(client: TestClient) -> None:
    """S1 只有 1 件：两个并发预约争抢，恰好一个成功，结果可按先后解释。"""
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    statuses: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def worker(rid: str) -> None:
        body = {
            "reservation_id": rid,
            "expires_at": utc_later(3600),
            "threshold_cents": 0,
            "discount_cents": 0,
            "items": [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        }
        barrier.wait()
        r = client.post("/mall/reservations", headers=MALL_HEADERS, json=body)
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(rid,)) for rid in ("C1", "C2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [201, 409]
    active = client.get("/mall/reservations", headers=MALL_HEADERS).json()
    assert len(active) == 1


def test_concurrent_inventory_cut_and_reservation(client: TestClient) -> None:
    """报量下调与新预约并发：无论谁先谁后，最终状态一定可行。"""
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def cutter() -> None:
        barrier.wait()
        r = client.put("/store/inventory", headers=S1_HEADERS,
                       json={"lines": [{"sku_id": "K1", "unsold_count": 0}]})
        with lock:
            results.append(f"cut:{r.status_code}")

    def booker() -> None:
        body = {
            "reservation_id": "CC1", "expires_at": utc_later(3600),
            "threshold_cents": 0, "discount_cents": 0,
            "items": [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        }
        barrier.wait()
        r = client.post("/mall/reservations", headers=MALL_HEADERS, json=body)
        with lock:
            results.append(f"book:{r.status_code}")

    threads = [threading.Thread(target=cutter), threading.Thread(target=booker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 两种先后都合法：预约先成功则报量被拒(409)；报量先成功则预约被拒(409)
    assert sorted(results) == ["book:201", "cut:409"] or \
           sorted(results) == ["book:409", "cut:200"], results
    # 最终不存在「库存为 0 却有有效承诺」的矛盾状态
    stock = inventory_map(client).get((S1, "K1"))
    active = client.get("/mall/reservations", headers=MALL_HEADERS).json()
    if stock == 0:
        assert active == []


def test_concurrent_complete_happens_once(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 4)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1]}],
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    ready(client, S1_HEADERS, "RV1", 2)

    statuses: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker() -> None:
        barrier.wait()
        r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                        json={"paid_cents": 2000})
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert statuses == [200] * 4
    assert inventory_map(client) == {(S1, "K1"): 2}  # 只扣一次
    from app.db import get_connection
    conn = get_connection()
    n = conn.execute("SELECT COUNT(*) c FROM orders WHERE order_id = 'RO-RV1'").fetchone()["c"]
    conn.close()
    assert n == 1


# ---------------------------------------------------------------- 持久化


def test_state_survives_restart_without_half_completion(client: TestClient) -> None:
    # 应用实际使用的库路径在 app.db 导入时已定格，不能再读环境变量
    # （其他测试模块可能在导入期改写 MALL_REFUND_DB）
    from app.db import DEFAULT_DB_PATH as db_path
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)

    # 模拟重启：用全新连接重新打开同一 SQLite 文件
    from app.db import get_connection
    conn = get_connection(db_path)
    row = conn.execute(
        "SELECT status FROM reservations WHERE reservation_id = 'RV1'"
    ).fetchone()
    assert row["status"] == "active"
    n = conn.execute(
        "SELECT COUNT(*) c FROM reservation_items WHERE reservation_id = 'RV1' "
        "AND status = 'ready'"
    ).fetchone()["c"]
    assert n == 1
    conn.close()

    # 重启后继续成交：订单与扣库存同事务提交，不存在半成交状态
    complete(client, "RV1", 1000)
    conn = get_connection(db_path)
    assert conn.execute(
        "SELECT paid_cents p FROM orders WHERE order_id = 'RO-RV1'"
    ).fetchone()["p"] == 1000
    assert conn.execute(
        "SELECT unsold_count u FROM store_inventory WHERE store_id = 'S01' AND sku_id = 'K1'"
    ).fetchone()["u"] == 1
    assert conn.execute(
        "SELECT status s FROM reservations WHERE reservation_id = 'RV1'"
    ).fetchone()["s"] == "completed"
    conn.close()


def test_list_reservations_include_finished(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 3)])
    create_reservation(client, "A1",
                       [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}])
    create_reservation(client, "A2",
                       [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}])
    client.post("/mall/reservations/A1/cancel", headers=MALL_HEADERS)
    active = client.get("/mall/reservations", headers=MALL_HEADERS).json()
    assert [r["reservation_id"] for r in active] == ["A2"]
    all_rows = client.get("/mall/reservations?include_finished=true",
                          headers=MALL_HEADERS).json()
    assert {r["reservation_id"] for r in all_rows} == {"A1", "A2"}


def test_complete_with_custom_order_id_and_collision(client: TestClient) -> None:
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 2)])
    # 先占用订单号 OCC
    r = client.post(
        "/mall/orders", headers=MALL_HEADERS,
        json={"order_id": "OCC", "threshold_cents": 0, "discount_cents": 0,
              "items": [{"item_id": "OCC-1", "store_id": S1, "name": "x",
                         "price_cents": 1}]},
    )
    assert r.status_code == 201
    create_reservation(client, "RV1",
                       [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}])
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    # 撞号整体拒绝，预约仍 active、库存未扣
    r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                    json={"paid_cents": 1000, "order_id": "OCC"})
    assert r.status_code == 409
    assert get_rv(client, "RV1")["status"] == "active"
    assert inventory_map(client) == {(S1, "K1"): 2}
    # 换一个自定义订单号成交
    r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                    json={"paid_cents": 1000, "order_id": "BESPOKE-1"})
    assert r.status_code == 200 and r.json()["order_id"] == "BESPOKE-1"
    # 重试时给不同订单号 → 409；同号同额仍幂等
    r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                    json={"paid_cents": 1000, "order_id": "OTHER"})
    assert r.status_code == 409
    r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                    json={"paid_cents": 1000, "order_id": "BESPOKE-1"})
    assert r.status_code == 200 and r.json()["order_id"] == "BESPOKE-1"
    assert inventory_map(client) == {(S1, "K1"): 1}


def test_complete_rejected_when_inventory_row_missing(client: TestClient) -> None:
    """固定后若门店库存行被报量流程整体移除，成交必须整体拒绝而非超卖。"""
    make_sku(client, "K1", "a", 1000)
    report(client, S1_HEADERS, S1, [("K1", 1)])
    create_reservation(client, "RV1",
                       [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}])
    fix(client, "RV1")
    ready(client, S1_HEADERS, "RV1", 1)
    # 直接删掉库存行模拟底账缺失：报量接口不允许清零删除行，这里用底层连接模拟
    from app.db import get_connection
    conn = get_connection()
    conn.execute("DELETE FROM store_inventory")
    conn.commit()
    conn.close()
    # 成交被整体拒绝，没有生成订单、预约仍是 active
    r = client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                    json={"paid_cents": 1000})
    assert r.status_code == 409
    assert get_rv(client, "RV1")["status"] == "active"
    assert client.get("/mall/orders/RO-RV1/reconciliation",
                      headers=MALL_HEADERS).status_code == 404
