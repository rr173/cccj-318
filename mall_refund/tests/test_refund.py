"""端到端测试：通过 FastAPI TestClient 覆盖全部核账规则。

运行：
    cd mall_refund && ../.venv/bin/python -m pytest tests/ -v
"""

from __future__ import annotations

import os
import tempfile

import pytest

# 必须在导入应用前指定独立测试数据库
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["MALL_REFUND_DB"] = _tmp.name
os.environ["MALL_ADMIN_KEY"] = "test-mall-key"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

MALL_HEADERS = {"X-Mall-Key": "test-mall-key"}
S1_HEADERS = {"X-Store-Key": "store-S01-key"}
S2_HEADERS = {"X-Store-Key": "store-S02-key"}


@pytest.fixture(scope="session")
def client() -> TestClient:
    # 作为上下文管理器使用才会触发 lifespan/startup（执行 init_db）
    with TestClient(app) as c:
        yield c


def create_order(client: TestClient, order_id: str, threshold: int, discount: int,
                 items: list[dict]) -> dict:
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


def pay(client: TestClient, order_id: str, amount: int) -> int:
    resp = client.post(
        f"/mall/orders/{order_id}/payment",
        headers=MALL_HEADERS,
        json={"paid_cents": amount},
    )
    return resp.status_code


def confirm(client: TestClient, headers: dict, item_id: str) -> int:
    return client.post(f"/store/items/{item_id}/confirm", headers=headers).status_code


def refund(client: TestClient, order_id: str, item_ids: list[str]):
    return client.post(
        f"/mall/orders/{order_id}/refunds",
        headers=MALL_HEADERS,
        json={"item_ids": item_ids},
    )


def reconciliation(client: TestClient, order_id: str) -> dict:
    resp = client.get(
        f"/mall/orders/{order_id}/reconciliation", headers=MALL_HEADERS
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------- 签单与收款


def test_sign_order_freezes_price_and_settlement(client: TestClient) -> None:
    body = create_order(
        client, "O1", threshold=10000, discount=2000,
        items=[
            {"item_id": "O1-A", "store_id": "S01", "name": "鞋", "price_cents": 6000},
            {"item_id": "O1-B", "store_id": "S02", "name": "包", "price_cents": 5000},
        ],
    )
    assert body["original_total"] == 11000
    assert body["payable_cents"] == 9000  # 满 10000 减 2000，商场承担
    for it in body["items"]:
        assert it["settlement_cents"] == it["price_cents"]  # 商户按原价结算

    # 未达门槛时满减不生效
    body2 = create_order(
        client, "O1B", threshold=10000, discount=2000,
        items=[{"item_id": "O1B-A", "store_id": "S01", "name": "袜", "price_cents": 8000}],
    )
    assert body2["payable_cents"] == 8000


def test_discount_must_not_exceed_threshold(client: TestClient) -> None:
    resp = client.post(
        "/mall/orders",
        headers=MALL_HEADERS,
        json={
            "order_id": "O-BAD",
            "threshold_cents": 1000,
            "discount_cents": 1001,
            "items": [
                {"item_id": "O-BAD-1", "store_id": "S01", "name": "x", "price_cents": 5000}
            ],
        },
    )
    assert resp.status_code == 422  # 模型层校验：满减额 > 门槛


def test_payment_must_match_payable_and_only_once(client: TestClient) -> None:
    create_order(
        client, "O2", 10000, 2000,
        [{"item_id": "O2-A", "store_id": "S01", "name": "x", "price_cents": 11000}],
    )
    assert pay(client, "O2", 8999) == 400  # 与应付 9000 不一致
    assert pay(client, "O2", 9000) == 200
    assert pay(client, "O2", 9000) == 409  # 首次收款不可重复登记


def test_bool_amount_rejected(client: TestClient) -> None:
    resp = client.post(
        "/mall/orders/O2/payment",
        headers=MALL_HEADERS,
        json={"paid_cents": True},
    )
    assert resp.status_code == 422
    # 浮点金额同样拒绝
    resp2 = client.post(
        "/mall/orders/O2/payment",
        headers=MALL_HEADERS,
        json={"paid_cents": 9000.5},
    )
    assert resp2.status_code == 422


# ---------------------------------------------------------------- 门店隔离


def test_store_isolation_and_confirmation_rules(client: TestClient) -> None:
    create_order(
        client, "O3", 10000, 2000,
        [
            {"item_id": "O3-A", "store_id": "S01", "name": "a", "price_cents": 6000},
            {"item_id": "O3-B", "store_id": "S02", "name": "b", "price_cents": 5000},
        ],
    )
    # 门店只能看到本店明细
    r = client.get("/store/items", headers=S1_HEADERS)
    ids = {i["item_id"] for i in r.json()}
    assert "O3-A" in ids and "O3-B" not in ids

    r = client.get("/store/items", headers=S1_HEADERS, params={"order_id": "O3"})
    assert [i["item_id"] for i in r.json()] == ["O3-A"]

    # S02 不能替 S01 验收：统一 404，不泄露他店商品
    assert confirm(client, S2_HEADERS, "O3-A") == 404
    # 无密钥/错密钥
    assert client.post("/store/items/O3-A/confirm").status_code == 401
    assert client.post(
        "/store/items/O3-A/confirm", headers={"X-Store-Key": "wrong"}
    ).status_code == 401

    # 正常验收 + 重复确认幂等拒绝
    assert confirm(client, S1_HEADERS, "O3-A") == 201
    assert confirm(client, S1_HEADERS, "O3-A") == 409

    # 未验收不能结算
    assert pay(client, "O3", 9000) == 200
    resp = refund(client, "O3", ["O3-A"])
    # O3-A 已确认，可以结算；先测未确认的 O3-B
    assert refund(client, "O3", ["O3-B"]).status_code == 409
    # O3-A 结算成功后，再次结算同一批被拒
    assert resp.status_code == 201
    assert refund(client, "O3", ["O3-A"]).status_code == 409
    # 已退款件不能再确认
    assert confirm(client, S1_HEADERS, "O3-A") == 409


# ---------------------------------------------------------------- 多轮退款与路径一致性


def _setup_order_o4(client: TestClient) -> None:
    create_order(
        client, "O4", 10000, 2000,
        [
            {"item_id": "O4-A", "store_id": "S01", "name": "a", "price_cents": 6000},
            {"item_id": "O4-B", "store_id": "S02", "name": "b", "price_cents": 5000},
        ],
    )
    pay(client, "O4", 9000)
    confirm(client, S1_HEADERS, "O4-A")
    confirm(client, S2_HEADERS, "O4-B")


def test_multi_round_refund_equals_single_round_net(client: TestClient) -> None:
    _setup_order_o4(client)

    # 第一轮：退 S01 的 6000 分，保留 5000（未达门槛，满减失效）
    r1 = refund(client, "O4", ["O4-A"]).json()
    assert r1["retained_payable"] == 5000
    assert r1["cumulative_due"] == 4000
    assert r1["customer_refund"] == 4000
    assert r1["receivable_delta"] == 0
    assert r1["merchant_chargeback"] == 6000  # S01 按原结算额冲回
    assert r1["mall_bearing_delta"] == 2000   # 商场不再承担满减
    assert r1["store_chargebacks"] == [
        {"store_id": "S01", "item_count": 1, "chargeback_cents": 6000}
    ]

    # 第二轮：退 S02 的 5000 分，保留为 0
    r2 = refund(client, "O4", ["O4-B"]).json()
    assert r2["retained_payable"] == 0
    assert r2["cumulative_due"] == 9000
    assert r2["customer_refund"] == 5000
    assert r2["merchant_chargeback"] == 5000
    assert r2["mall_bearing_delta"] == 0  # 满减已失效，不再变化

    rec = reconciliation(client, "O4")
    assert rec["total_customer_refunded"] == 9000  # 实付全退
    assert rec["total_customer_receivable"] == 0
    assert rec["mall_bearing_signed"] == 2000
    assert rec["mall_bearing_released"] == 2000
    assert rec["mall_bearing_current"] == 0
    assert {s["store_id"]: s["chargeback_cents"] for s in rec["store_chargebacks"]} == {
        "S01": 6000,
        "S02": 5000,
    }
    # 核账恒等式：实退 - 待补 = 原实付 - 保留应付
    assert (
        rec["total_customer_refunded"] - rec["total_customer_receivable"]
        == rec["paid_cents"] - rec["retained_payable"]
    )

    # 一次性退相同商品的对照订单：最终净额必须一致
    create_order(
        client, "O4-ONESHOT", 10000, 2000,
        [
            {"item_id": "OS-A", "store_id": "S01", "name": "a", "price_cents": 6000},
            {"item_id": "OS-B", "store_id": "S02", "name": "b", "price_cents": 5000},
        ],
    )
    pay(client, "O4-ONESHOT", 9000)
    confirm(client, S1_HEADERS, "OS-A")
    confirm(client, S2_HEADERS, "OS-B")
    one = refund(client, "O4-ONESHOT", ["OS-A", "OS-B"]).json()
    assert one["customer_refund"] == 9000
    rec_one = reconciliation(client, "O4-ONESHOT")
    assert (
        rec_one["total_customer_refunded"] - rec_one["total_customer_receivable"]
        == rec["total_customer_refunded"] - rec["total_customer_receivable"]
    )
    # 一次退款动作覆盖多店
    assert {s["store_id"] for s in one["store_chargebacks"]} == {"S01", "S02"}


def test_receivable_when_cumulative_due_drops_then_offset(client: TestClient) -> None:
    # 门槛=满减额=2000（满减额不得高于门槛，取等值），三件合计 12000，应付 10000
    # 第一轮退 A(10000) 后保留 2000 恰好仍达门槛；第二轮退 C(1500) 跌破门槛，
    # 退件价值 1500 < 满减 2000，累计应退不升反降 500，触发客户待补。
    create_order(
        client, "O5", 2000, 2000,
        [
            {"item_id": "O5-A", "store_id": "S01", "name": "a", "price_cents": 10000},
            {"item_id": "O5-B", "store_id": "S01", "name": "b", "price_cents": 500},
            {"item_id": "O5-C", "store_id": "S02", "name": "c", "price_cents": 1500},
        ],
    )
    pay(client, "O5", 10000)
    for i, h in [("O5-A", S1_HEADERS), ("O5-B", S1_HEADERS), ("O5-C", S2_HEADERS)]:
        confirm(client, h, i)

    # 第一轮退 A(10000)：保留 2000 恰好达门槛，满减继续有效
    # 保留应付 = 2000-2000 = 0；累计应退 = 10000-0 = 10000
    r1 = refund(client, "O5", ["O5-A"]).json()
    assert r1["retained_payable"] == 0
    assert r1["cumulative_due"] == 10000
    assert r1["customer_refund"] == 10000
    assert r1["mall_bearing_delta"] == 0      # 满减仍有效
    assert r1["merchant_chargeback"] == 10000

    # 第二轮退 C(1500)：保留 500 < 门槛，满减失效
    # 保留应付由 0 变为 500；累计应退由 10000 降到 9500（delta=-500）
    # 不产生负数退款，登记客户待补 500
    r2 = refund(client, "O5", ["O5-C"]).json()
    assert r2["retained_payable"] == 500
    assert r2["cumulative_due"] == 9500
    assert r2["customer_refund"] == 0
    assert r2["receivable_delta"] == 500
    assert r2["mall_bearing_delta"] == 2000   # 商场承担额释放，不摊给门店

    rec = reconciliation(client, "O5")
    assert rec["total_customer_refunded"] == 10000
    assert rec["total_customer_receivable"] == 500
    # 核账恒等式：实退 - 待补 = 原实付 - 保留应付 = 9500
    assert rec["total_customer_refunded"] - rec["total_customer_receivable"] == 9500

    # 第三轮退 B(500)：保留为 0，新增应退 500，先冲待补 500，本轮实退 0
    r3 = refund(client, "O5", ["O5-B"]).json()
    assert r3["customer_refund"] == 0
    assert r3["receivable_delta"] == -500     # 待补冲平
    assert r3["cumulative_due"] == 10000      # 全部退完，应退=原实付

    rec = reconciliation(client, "O5")
    assert rec["total_customer_refunded"] == 10000
    assert rec["total_customer_receivable"] == 0
    assert rec["retained_payable"] == 0
    # 商户冲回不跨店：S01 冲 10000+500，S02 冲 1500
    assert {s["store_id"]: s["chargeback_cents"] for s in rec["store_chargebacks"]} == {
        "S01": 10500,
        "S02": 1500,
    }
    # 商场承担额：签单 2000，因满减失效全部释放，不挪到任何店
    assert rec["mall_bearing_signed"] == 2000
    assert rec["mall_bearing_released"] == 2000
    assert rec["mall_bearing_current"] == 0

    # 对照：一次性退 A+B+C，最终净客户差额必须一致，且无待补中间态
    create_order(
        client, "O5-ONESHOT", 2000, 2000,
        [
            {"item_id": "O5S-A", "store_id": "S01", "name": "a", "price_cents": 10000},
            {"item_id": "O5S-B", "store_id": "S01", "name": "b", "price_cents": 500},
            {"item_id": "O5S-C", "store_id": "S02", "name": "c", "price_cents": 1500},
        ],
    )
    pay(client, "O5-ONESHOT", 10000)
    for i, h in [("O5S-A", S1_HEADERS), ("O5S-B", S1_HEADERS), ("O5S-C", S2_HEADERS)]:
        confirm(client, h, i)
    one = refund(client, "O5-ONESHOT", ["O5S-A", "O5S-B", "O5S-C"]).json()
    assert one["customer_refund"] == 10000
    rec_one = reconciliation(client, "O5-ONESHOT")
    assert (
        rec_one["total_customer_refunded"] - rec_one["total_customer_receivable"]
        == rec["total_customer_refunded"] - rec["total_customer_receivable"]
        == 10000
    )


def test_single_round_receivable(client: TestClient) -> None:
    # 一轮内直接跌破门槛且退件价值小于满减：单轮即产生待补
    # 门槛=满减=2000，合计 3000，应付 1000；退 1500 后保留 1500 < 2000
    create_order(
        client, "O6", 2000, 2000,
        [
            {"item_id": "O6-A", "store_id": "S01", "name": "a", "price_cents": 1500},
            {"item_id": "O6-B", "store_id": "S02", "name": "b", "price_cents": 1500},
        ],
    )
    pay(client, "O6", 1000)
    confirm(client, S1_HEADERS, "O6-A")
    r = refund(client, "O6", ["O6-A"]).json()
    # 保留 1500，满减失效，保留应付 1500；累计应退 1000-1500 = -500
    assert r["retained_payable"] == 1500
    assert r["cumulative_due"] == -500
    assert r["customer_refund"] == 0       # 不允许负数退款
    assert r["receivable_delta"] == 500    # 登记待补 500
    assert r["mall_bearing_delta"] == 2000
    rec = reconciliation(client, "O6")
    assert rec["total_customer_refunded"] == 0
    assert rec["total_customer_receivable"] == 500
    # 恒等式：0 - 500 = 1000 - 1500
    assert rec["total_customer_refunded"] - rec["total_customer_receivable"] == -500

    # 再退 B：保留为 0，新增应退 1500，先冲待补 500，实退 1000
    confirm(client, S2_HEADERS, "O6-B")
    r2 = refund(client, "O6", ["O6-B"]).json()
    assert r2["customer_refund"] == 1000
    assert r2["receivable_delta"] == -500
    rec = reconciliation(client, "O6")
    assert rec["total_customer_refunded"] == 1000
    assert rec["total_customer_receivable"] == 0


def test_customer_ledger_hides_store_details(client: TestClient) -> None:
    r = client.get("/customer/orders/O5/ledger")
    assert r.status_code == 200
    data = r.json()
    assert set(data.keys()) == {
        "order_id", "paid_cents",
        "total_customer_refunded", "total_customer_receivable",
    }
    assert data["total_customer_refunded"] == 10000
    assert data["total_customer_receivable"] == 0
    assert client.get("/customer/orders/NOPE/ledger").status_code == 404


def test_mall_endpoints_require_key(client: TestClient) -> None:
    assert client.get("/mall/orders/O1/reconciliation").status_code == 401
    assert client.get(
        "/mall/orders/O1/reconciliation", headers={"X-Mall-Key": "bad"}
    ).status_code == 401


def test_refund_requires_payment_and_known_items(client: TestClient) -> None:
    create_order(
        client, "O7", 10000, 2000,
        [{"item_id": "O7-A", "store_id": "S01", "name": "a", "price_cents": 11000}],
    )
    # 未收款不能退款
    assert refund(client, "O7", ["O7-A"]).status_code == 400
    pay(client, "O7", 9000)
    # 不存在的件
    assert refund(client, "O7", ["NO-SUCH"]).status_code == 404
    # 未验收
    assert refund(client, "O7", ["O7-A"]).status_code == 409


def test_duplicate_item_id_in_one_refund_is_idempotent(client: TestClient) -> None:
    create_order(
        client, "O8", 10000, 2000,
        [{"item_id": "O8-A", "store_id": "S01", "name": "a", "price_cents": 11000}],
    )
    pay(client, "O8", 9000)
    confirm(client, S1_HEADERS, "O8-A")
    r = refund(client, "O8", ["O8-A", "O8-A"])
    assert r.status_code == 201
    assert r.json()["item_ids"] == ["O8-A"]
    assert r.json()["merchant_chargeback"] == 11000


def test_concurrent_settlement_never_uses_item_twice(client: TestClient) -> None:
    """10 个线程并发结算各自不相交的退件，全部成功且每件只退一次。"""
    import threading

    n = 10
    items = [
        {"item_id": f"O9-{i:02d}", "store_id": "S01", "name": f"x{i}", "price_cents": 1000}
        for i in range(n)
    ]
    # 合计 10000 正好达门槛，满减 1000，应付 9000
    create_order(client, "O9", 10000, 1000, items)
    pay(client, "O9", 9000)
    for it in items:
        confirm(client, S1_HEADERS, it["item_id"])

    errors: list[Exception] = []
    results: list[int] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            resp = refund(client, "O9", [f"O9-{idx:02d}"])
            with lock:
                results.append(resp.status_code)
        except Exception as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert sorted(results) == [201] * n

    rec = reconciliation(client, "O9")
    # 每件只退一次：10 件 x 1000 分
    assert sum(s["item_count"] for s in rec["store_chargebacks"]) == n
    assert sum(s["chargeback_cents"] for s in rec["store_chargebacks"]) == 10000
    assert rec["refund_count"] == n
    assert rec["retained_payable"] == 0
    # 最终客户净额 = 原实付 9000
    assert rec["total_customer_refunded"] - rec["total_customer_receivable"] == 9000


def test_concurrent_same_item_only_one_wins(client: TestClient) -> None:
    """两个线程抢同一件退件：至多一个成功，绝不能退两次。"""
    import threading

    create_order(
        client, "O10", 10000, 1000,
        [
            {"item_id": "O10-A", "store_id": "S01", "name": "a", "price_cents": 6000},
            {"item_id": "O10-B", "store_id": "S01", "name": "b", "price_cents": 6000},
        ],
    )
    pay(client, "O10", 11000)
    confirm(client, S1_HEADERS, "O10-A")
    confirm(client, S1_HEADERS, "O10-B")

    statuses: list[int] = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()  # 尽量同时发出请求
        resp = refund(client, "O10", ["O10-A"])
        with lock:
            statuses.append(resp.status_code)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(statuses) == sorted([409, 201])
    rec = reconciliation(client, "O10")
    # A 只被冲回一次
    assert rec["store_chargebacks"][0]["chargeback_cents"] == 6000
    assert rec["store_chargebacks"][0]["item_count"] == 1

