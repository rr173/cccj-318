"""门店间调拨端到端测试：开单留货、撤销、发出、分批交接、结清、
盘点依据失效、门店隔离、幂等与并发。

运行：
    cd mall_refund && .venv/bin/python -m pytest tests/test_transfer.py -v
"""

from __future__ import annotations

import datetime as dt
import threading

import pytest
from fastapi.testclient import TestClient

from app.main import app

MALL_HEADERS = {"X-Mall-Key": "test-mall-key"}
S1_HEADERS = {"X-Store-Key": "store-S01-key"}
S2_HEADERS = {"X-Store-Key": "store-S02-key"}
S3_HEADERS = {"X-Store-Key": "store-S03-key"}
S1, S2, S3 = "S01", "S02", "S03"


@pytest.fixture(scope="module")
def client() -> TestClient:
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean_tables(client: TestClient) -> None:
    """每个用例前清空全部业务表，并保证第三家门店存在（隔离测试用）。"""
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
    conn.execute(
        "INSERT OR IGNORE INTO stores(store_id, store_name, api_key) "
        "VALUES ('S03', '三号门店', 'store-S03-key')"
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers


def utc_later(seconds: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()


def make_sku(client: TestClient, sku_id: str, name: str = "n", price: int = 1000) -> None:
    r = client.post(
        f"/mall/skus/{sku_id}", headers=MALL_HEADERS,
        json={"name": name, "price_cents": price},
    )
    assert r.status_code == 201, r.text


def report(client: TestClient, headers: dict, lines: list[tuple[str, int]],
           basis: list[dict] | None = None, expect: int = 200):
    body: dict = {"lines": [{"sku_id": s, "unsold_count": n} for s, n in lines]}
    if basis is not None:
        body["basis"] = basis
    r = client.put("/store/inventory", headers=headers, json=body)
    assert r.status_code == expect, r.text
    return r


def inventory_map(client: TestClient) -> dict[tuple[str, str], int]:
    rows = client.get("/mall/inventory", headers=MALL_HEADERS).json()
    return {(r["store_id"], r["sku_id"]): r["unsold_count"] for r in rows}


def version_map(client: TestClient, headers: dict) -> dict[str, int]:
    basis = client.get("/store/inventory/basis", headers=headers).json()
    return {line["sku_id"]: line["version"] for line in basis["lines"]}


def create_transfer(client: TestClient, transfer_id: str, lines: list[tuple[str, int]],
                    from_store: str = S1, to_store: str = S2, expect: int = 201):
    body = {
        "transfer_id": transfer_id,
        "from_store": from_store,
        "to_store": to_store,
        "lines": [{"sku_id": s, "quantity": q} for s, q in lines],
    }
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json=body)
    assert r.status_code == expect, r.text
    return r, body


def get_transfer(client: TestClient, tid: str, headers: dict | None = None,
                 expect: int = 200) -> dict:
    r = client.get(f"/mall/transfers/{tid}", headers=headers or MALL_HEADERS)
    assert r.status_code == expect, r.text
    return r.json()


def line_of(view: dict, sku_id: str) -> dict:
    return next(line for line in view["lines"] if line["sku_id"] == sku_id)


def ship(client: TestClient, headers: dict, tid: str, expect: int = 200):
    r = client.post(f"/store/transfers/{tid}/ship", headers=headers)
    assert r.status_code == expect, r.text
    return r


def receive(client: TestClient, headers: dict, tid: str, op_id: str,
            lines: list[tuple[str, int]], expect: int = 200):
    r = client.post(
        f"/store/transfers/{tid}/receive", headers=headers,
        json={"op_id": op_id,
              "lines": [{"sku_id": s, "quantity": q} for s, q in lines]},
    )
    assert r.status_code == expect, r.text
    return r


def do_return(client: TestClient, headers: dict, tid: str, op_id: str,
              lines: list[tuple[str, int]], expect: int = 200):
    r = client.post(
        f"/store/transfers/{tid}/return", headers=headers,
        json={"op_id": op_id,
              "lines": [{"sku_id": s, "quantity": q} for s, q in lines]},
    )
    assert r.status_code == expect, r.text
    return r


def loss(client: TestClient, tid: str, op_id: str,
         lines: list[tuple[str, int]], expect: int = 200):
    r = client.post(
        f"/mall/transfers/{tid}/loss", headers=MALL_HEADERS,
        json={"op_id": op_id,
              "lines": [{"sku_id": s, "quantity": q} for s, q in lines]},
    )
    assert r.status_code == expect, r.text
    return r


def create_reservation(client: TestClient, rid: str, items: list[dict],
                       expect: int = 201):
    body = {
        "reservation_id": rid,
        "expires_at": utc_later(3600),
        "threshold_cents": 0,
        "discount_cents": 0,
        "items": items,
    }
    r = client.post("/mall/reservations", headers=MALL_HEADERS, json=body)
    assert r.status_code == expect, r.text
    return r


# ---------------------------------------------------------------- 开单留货


def test_create_holds_stock_without_reducing_unsold(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    r, _ = create_transfer(client, "T1", [("K1", 2)])
    view = r.json()
    assert view["status"] == "open"
    assert line_of(view, "K1") == {
        "sku_id": "K1", "ordered": 2, "pending": 2, "in_transit": 0,
        "received": 0, "returned": 0, "lost": 0,
    }
    # 留货仍计在发货店未售总数里
    assert inventory_map(client) == {(S1, "K1"): 5}
    # 但不能再承诺给预约：可承诺容量 = 5 - 2 = 3
    create_reservation(
        client, "RV-TOO-MANY",
        [{"sku_id": "K1", "quantity": 4, "acceptable_stores": [S1]}],
        expect=409,
    )
    create_reservation(
        client, "RV-OK",
        [{"sku_id": "K1", "quantity": 3, "acceptable_stores": [S1]}],
    )


def test_create_rejected_when_breaking_reservations(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    report(client, S2_HEADERS, [("K1", 3)])
    # RV1 两件未固定（可改配），RV2 一件只接受 S2
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S1, S2]}],
    )
    create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S2]}],
    )
    # 留 3 件：S1 余 -1 → 不可行，整单拒绝不落库
    create_transfer(client, "T-BAD", [("K1", 3)], expect=409)
    assert client.get("/mall/transfers/T-BAD", headers=MALL_HEADERS).status_code == 404
    # 留 2 件：S1 余 0，RV1 两件改配 S2（S2 容量 3 够 RV1×2 + RV2×1）→ 可行
    create_transfer(client, "T1", [("K1", 2)])
    rv1 = client.get("/mall/reservations/RV1", headers=MALL_HEADERS).json()
    # 未固定件不被调拨固定，仍可改配
    assert all(i["status"] == "held" and i["store_id"] is None for i in rv1["items"])
    # 自动固定必须全部落到 S2（S1 容量已被调拨留货占满）
    client.post("/mall/reservations/RV1/fix", headers=MALL_HEADERS, json={})
    rv1 = client.get("/mall/reservations/RV1", headers=MALL_HEADERS).json()
    assert all(i["store_id"] == S2 for i in rv1["items"])


def test_fixed_pick_list_untouched_by_transfer(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    client.post("/mall/reservations/RV1/fix", headers=MALL_HEADERS, json={})
    # 开调拨留 1 件：S1 容量 2 - 固定 1 - 留货 1 = 0，仍可行
    create_transfer(client, "T1", [("K1", 1)])
    rv1 = client.get("/mall/reservations/RV1", headers=MALL_HEADERS).json()
    # 固定清单不变
    assert rv1["items"][0]["status"] == "fixed"
    assert rv1["items"][0]["store_id"] == S1


def test_create_idempotent_and_content_conflict(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 3)])
    _, body = create_transfer(client, "T1", [("K1", 2)])
    # 同号同内容重试：200 幂等，不重复留货（容量仍够 1 件预约）
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json=body)
    assert r.status_code == 200 and r.json()["transfer_id"] == "T1"
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 同号不同内容：409
    bad = dict(body, lines=[{"sku_id": "K1", "quantity": 1}])
    assert client.post("/mall/transfers", headers=MALL_HEADERS,
                       json=bad).status_code == 409
    # 同店两单各自留货，容量累计
    create_transfer(client, "T2", [("K1", 1)], expect=409)  # 3-2-1预约=0，再留1不行


def test_create_validation(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    # 发货店 = 收货店 → 422
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
        "transfer_id": "T-SAME", "from_store": S1, "to_store": S1,
        "lines": [{"sku_id": "K1", "quantity": 1}]})
    assert r.status_code == 422
    # 数量非正整数 → 422
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
        "transfer_id": "T-ZERO", "from_store": S1, "to_store": S2,
        "lines": [{"sku_id": "K1", "quantity": 0}]})
    assert r.status_code == 422
    # 单内 SKU 重复 → 422
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
        "transfer_id": "T-DUP", "from_store": S1, "to_store": S2,
        "lines": [{"sku_id": "K1", "quantity": 1},
                  {"sku_id": "K1", "quantity": 1}]})
    assert r.status_code == 422
    # SKU / 门店不存在 → 404
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
        "transfer_id": "T-NOSKU", "from_store": S1, "to_store": S2,
        "lines": [{"sku_id": "NOPE", "quantity": 1}]})
    assert r.status_code == 404
    r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
        "transfer_id": "T-NOSTORE", "from_store": S1, "to_store": "S99",
        "lines": [{"sku_id": "K1", "quantity": 1}]})
    assert r.status_code == 404


# ---------------------------------------------------------------- 撤销


def test_cancel_open_transfer_releases_hold(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_transfer(client, "T1", [("K1", 2)])
    # 留货占满容量，预约不可行
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
        expect=409,
    )
    r = client.post("/mall/transfers/T1/cancel", headers=MALL_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    # 重复撤销幂等
    assert client.post("/mall/transfers/T1/cancel",
                       headers=MALL_HEADERS).json()["status"] == "cancelled"
    # 留货立即释放，无需清理
    create_reservation(
        client, "RV2",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    # 已撤销单号不复活（同内容也 409）
    create_transfer(client, "T1", [("K1", 2)], expect=409)


# ---------------------------------------------------------------- 发出


def test_ship_deducts_inventory_and_tracks_in_transit(client: TestClient) -> None:
    make_sku(client, "K1")
    make_sku(client, "K2")
    report(client, S1_HEADERS, [("K1", 5), ("K2", 3)])
    create_transfer(client, "T1", [("K1", 2), ("K2", 1)])
    ship(client, S1_HEADERS, "T1")
    view = get_transfer(client, "T1")
    assert view["status"] == "shipped" and view["shipped_at"] is not None
    assert line_of(view, "K1")["in_transit"] == 2
    assert line_of(view, "K1")["pending"] == 0
    assert line_of(view, "K2")["in_transit"] == 1
    # 货从发货店未售总数扣除；在途货不计入任何门店库存
    assert inventory_map(client) == {(S1, "K1"): 3, (S1, "K2"): 2}
    # 重复发出幂等，不重复扣
    ship(client, S1_HEADERS, "T1")
    assert inventory_map(client) == {(S1, "K1"): 3, (S1, "K2"): 2}
    # 已发出不能撤销
    assert client.post("/mall/transfers/T1/cancel",
                       headers=MALL_HEADERS).status_code == 409
    # 在途货尚不能在收货店预约：S2 未报量，容量为 0
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S2]}],
        expect=409,
    )


def test_ship_permission_and_not_found(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_transfer(client, "T1", [("K1", 1)])
    # 收货店不能发出：404（不泄露）
    ship(client, S2_HEADERS, "T1", expect=404)
    # 第三家店不能发出：404
    ship(client, S3_HEADERS, "T1", expect=404)
    # 无密钥 401
    assert client.post("/store/transfers/T1/ship").status_code == 401
    # 不存在的单 404
    ship(client, S1_HEADERS, "T-NOPE", expect=404)
    # 撤销后不能发出
    client.post("/mall/transfers/T1/cancel", headers=MALL_HEADERS)
    ship(client, S1_HEADERS, "T1", expect=409)


# ---------------------------------------------------------------- 交接


def test_receive_partial_batches_and_tracking(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 3)])
    ship(client, S1_HEADERS, "T1")
    # 收货店分批确认收到
    view = receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 1)]).json()
    assert line_of(view, "K1")["in_transit"] == 2
    assert line_of(view, "K1")["received"] == 1
    assert inventory_map(client)[(S2, "K1")] == 1
    view = receive(client, S2_HEADERS, "T1", "OP-2", [("K1", 1)]).json()
    assert line_of(view, "K1")["in_transit"] == 1
    assert inventory_map(client)[(S2, "K1")] == 2
    # 只能处理在途货：超出在途 409
    receive(client, S2_HEADERS, "T1", "OP-3", [("K1", 2)], expect=409)
    # 单内不存在的 SKU → 400
    receive(client, S2_HEADERS, "T1", "OP-4", [("K9", 1)], expect=400)
    # 收到的货立即可在收货店预约
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 2, "acceptable_stores": [S2]}],
    )


def test_return_and_loss_destinations(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 4)])
    ship(client, S1_HEADERS, "T1")
    # 发货店确认退回 1 件：发货店库存增加
    view = do_return(client, S1_HEADERS, "T1", "OP-R1", [("K1", 1)]).json()
    assert line_of(view, "K1")["returned"] == 1
    assert inventory_map(client)[(S1, "K1")] == 2  # 5 - 4 + 1
    # 商场确认损失 1 件：不加回任何库存
    view = loss(client, "T1", "OP-L1", [("K1", 1)]).json()
    assert line_of(view, "K1")["lost"] == 1
    assert inventory_map(client) == {(S1, "K1"): 2}
    # 收货 2 件后整单去向明确 → 结清
    view = receive(client, S2_HEADERS, "T1", "OP-C1", [("K1", 2)]).json()
    assert view["status"] == "settled" and view["settled_at"] is not None
    assert line_of(view, "K1")["in_transit"] == 0
    assert inventory_map(client) == {(S1, "K1"): 2, (S2, "K1"): 2}
    # 结清后新操作号不能再交接
    receive(client, S2_HEADERS, "T1", "OP-X", [("K1", 1)], expect=409)
    loss(client, "T1", "OP-Y", [("K1", 1)], expect=409)


def test_one_unit_one_final_destination(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 3)])
    create_transfer(client, "T1", [("K1", 3)])
    ship(client, S1_HEADERS, "T1")
    receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 2)])
    do_return(client, S1_HEADERS, "T1", "OP-2", [("K1", 1)])
    # 在途已清零：任何去向都不能再处理
    loss(client, "T1", "OP-3", [("K1", 1)], expect=409)
    view = get_transfer(client, "T1")
    assert view["status"] == "settled"
    assert line_of(view, "K1")["received"] == 2
    assert line_of(view, "K1")["returned"] == 1
    assert line_of(view, "K1")["lost"] == 0


def test_op_id_idempotent_and_conflict(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 3)])
    ship(client, S1_HEADERS, "T1")
    body = {"op_id": "OP-1", "lines": [{"sku_id": "K1", "quantity": 2}]}
    r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS, json=body)
    assert r.status_code == 200
    # 同操作号同内容重试：幂等，不重复加库存
    r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS, json=body)
    assert r.status_code == 200
    assert inventory_map(client)[(S2, "K1")] == 2
    # 同操作号不同内容：409（件数不同 / 操作类型不同都算）
    bad = {"op_id": "OP-1", "lines": [{"sku_id": "K1", "quantity": 1}]}
    assert client.post("/store/transfers/T1/receive", headers=S2_HEADERS,
                       json=bad).status_code == 409
    assert client.post("/store/transfers/T1/return", headers=S1_HEADERS,
                       json=body).status_code == 409
    # 不同操作号同内容：正常处理（在途还剩 1 件）
    r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS,
                    json={"op_id": "OP-2",
                          "lines": [{"sku_id": "K1", "quantity": 1}]})
    assert r.status_code == 200
    assert inventory_map(client)[(S2, "K1")] == 3
    # 整单结清后，最后一笔操作重试仍幂等返回（不报错、不重复处理）
    view = get_transfer(client, "T1")
    assert view["status"] == "settled"
    r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS,
                    json={"op_id": "OP-2",
                          "lines": [{"sku_id": "K1", "quantity": 1}]})
    assert r.status_code == 200 and r.json()["status"] == "settled"
    assert inventory_map(client)[(S2, "K1")] == 3


def test_op_requires_shipped_state(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_transfer(client, "T1", [("K1", 1)])
    # 未发出没有在途货
    receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 1)], expect=409)
    do_return(client, S1_HEADERS, "T1", "OP-2", [("K1", 1)], expect=409)
    loss(client, "T1", "OP-3", [("K1", 1)], expect=409)
    # 撤销后同样没有在途货
    client.post("/mall/transfers/T1/cancel", headers=MALL_HEADERS)
    receive(client, S2_HEADERS, "T1", "OP-4", [("K1", 1)], expect=409)


# ---------------------------------------------------------------- 门店隔离


def test_store_isolation(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 3)])
    create_transfer(client, "T1", [("K1", 2)])
    # 当事两店与商场都能查
    assert client.get("/store/transfers/T1", headers=S1_HEADERS).status_code == 200
    assert client.get("/store/transfers/T1", headers=S2_HEADERS).status_code == 200
    # 第三家店：查看与操作统一 404，不泄露存在性
    assert client.get("/store/transfers/T1", headers=S3_HEADERS).status_code == 404
    receive(client, S3_HEADERS, "T1", "OP-1", [("K1", 1)], expect=404)
    do_return(client, S3_HEADERS, "T1", "OP-2", [("K1", 1)], expect=404)
    # 第三家店的调拨列表为空
    assert client.get("/store/transfers", headers=S3_HEADERS).json() == []
    # 当事店列表包含本单；视图不含任何门店库存总数或顾客/预约明细
    mine = client.get("/store/transfers", headers=S1_HEADERS).json()
    assert [t["transfer_id"] for t in mine] == ["T1"]
    assert "unsold_count" not in mine[0] and "items" not in mine[0]
    # 发货店不能确认收到，收货店不能确认退回（角色不符 → 404）
    ship(client, S1_HEADERS, "T1")
    receive(client, S1_HEADERS, "T1", "OP-3", [("K1", 1)], expect=404)
    do_return(client, S2_HEADERS, "T1", "OP-4", [("K1", 1)], expect=404)


def test_transfer_is_not_a_sale(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 3)])
    create_transfer(client, "T1", [("K1", 2)])
    ship(client, S1_HEADERS, "T1")
    receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 2)])
    # 不产生订单、退款或商户结算
    from app.db import get_connection
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM refunds").fetchone()["c"] == 0
    conn.close()
    acc1 = client.get(f"/mall/stores/{S1}/account", headers=MALL_HEADERS).json()
    acc2 = client.get(f"/mall/stores/{S2}/account", headers=MALL_HEADERS).json()
    assert acc1["accrued_cents"] == 0 and acc2["accrued_cents"] == 0


# ---------------------------------------------------------------- 报量与盘点依据


def test_report_cannot_encroach_pending_transfer(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 2)])
    # 新报量不能侵占仍待发的货：报 1 < 留货 2 → 整次拒绝
    report(client, S1_HEADERS, [("K1", 1)], expect=409)
    assert inventory_map(client) == {(S1, "K1"): 5}
    # 报 3（容量 3-2=1）与报 2（容量 0）都允许：留货仍在店内
    report(client, S1_HEADERS, [("K1", 3)])
    report(client, S1_HEADERS, [("K1", 2)])
    # 报量不能代替交接确认：单仍 open、待发 2 件，不因为报量而发出
    view = get_transfer(client, "T1")
    assert view["status"] == "open" and line_of(view, "K1")["pending"] == 2


def test_stocktake_basis_stale_after_any_inventory_change(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 2)])

    # 取得盘点依据
    basis = client.get("/store/inventory/basis", headers=S1_HEADERS).json()
    assert basis["store_id"] == S1
    k1 = {l["sku_id"]: l for l in basis["lines"]}["K1"]
    assert k1["unsold_count"] == 5 and k1["version"] == 1
    old_basis = [{"sku_id": "K1", "version": k1["version"]}]

    # 依据取得后发生调拨发出（5 → 3）：旧盘点整次拒绝
    ship(client, S1_HEADERS, "T1")
    report(client, S1_HEADERS, [("K1", 3)], basis=old_basis, expect=409)

    # 退回使件数变回原值（3 → 5）：旧依据仍须拒绝
    do_return(client, S1_HEADERS, "T1", "OP-R1", [("K1", 2)])
    assert inventory_map(client)[(S1, "K1")] == 5
    report(client, S1_HEADERS, [("K1", 5)], basis=old_basis, expect=409)

    # 重新取依据后提交成功
    new_version = version_map(client, S1_HEADERS)["K1"]
    assert new_version == 3  # 首次报量 1 + 发出 1 + 退回 1（结清不影响库存）
    report(client, S1_HEADERS, [("K1", 5)],
           basis=[{"sku_id": "K1", "version": new_version}])

    # 不带依据的直接报量也使旧依据失效
    basis2 = [{"sku_id": "K1", "version": version_map(client, S1_HEADERS)["K1"]}]
    report(client, S1_HEADERS, [("K1", 5)])
    report(client, S1_HEADERS, [("K1", 5)], basis=basis2, expect=409)


def test_stocktake_basis_stale_after_reservation_completion(client: TestClient) -> None:
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_reservation(
        client, "RV1",
        [{"sku_id": "K1", "quantity": 1, "acceptable_stores": [S1]}],
    )
    client.post("/mall/reservations/RV1/fix", headers=MALL_HEADERS, json={})
    client.post("/store/reservations/RV1/items/1/ready", headers=S1_HEADERS)

    old_basis = [{"sku_id": "K1", "version": version_map(client, S1_HEADERS)["K1"]}]
    # 预约成交扣减使依据失效
    client.post("/mall/reservations/RV1/complete", headers=MALL_HEADERS,
                json={"paid_cents": 1000})
    report(client, S1_HEADERS, [("K1", 1)], basis=old_basis, expect=409)
    # 重新取依据后成功
    report(client, S1_HEADERS, [("K1", 1)],
           basis=[{"sku_id": "K1",
                   "version": version_map(client, S1_HEADERS)["K1"]}])


def test_stocktake_basis_must_cover_reported_skus(client: TestClient) -> None:
    make_sku(client, "K1")
    make_sku(client, "K2")
    report(client, S1_HEADERS, [("K1", 2), ("K2", 2)])
    basis = client.get("/store/inventory/basis", headers=S1_HEADERS).json()
    k1_basis = [l for l in basis["lines"] if l["sku_id"] == "K1"]
    # 依据未覆盖全部所报 SKU → 400
    report(client, S1_HEADERS, [("K1", 2), ("K2", 2)],
           basis=[{"sku_id": "K1", "version": k1_basis[0]["version"]}],
           expect=400)
    # 覆盖且版本一致 → 成功；依据里多带的 SKU 不影响
    full_basis = [{"sku_id": l["sku_id"], "version": l["version"]}
                  for l in basis["lines"]]
    report(client, S1_HEADERS, [("K1", 1)], basis=full_basis)
    assert inventory_map(client)[(S1, "K1")] == 1
    assert inventory_map(client)[(S1, "K2")] == 2  # 未上报的 SKU 维持原数


def test_report_excludes_in_transit_and_includes_pending(client: TestClient) -> None:
    """报量语义：含已留待发、不含在途；收货/退回后按实际接收门店入账。"""
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 5)])
    create_transfer(client, "T1", [("K1", 2)])
    # 留货期间：发货店未售总数含待发留货
    assert inventory_map(client) == {(S1, "K1"): 5}
    ship(client, S1_HEADERS, "T1")
    # 发出后：在途货不在任何门店报量中
    assert inventory_map(client) == {(S1, "K1"): 3}
    # 收货 1、退回 1：分别增加实际接收门店的未售库存
    receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 1)])
    do_return(client, S1_HEADERS, "T1", "OP-2", [("K1", 1)])
    assert inventory_map(client) == {(S1, "K1"): 4, (S2, "K1"): 1}
    assert get_transfer(client, "T1")["status"] == "settled"


# ---------------------------------------------------------------- 并发


def test_concurrent_transfer_and_reservation(client: TestClient) -> None:
    """容量 1：调拨开单与预约并发争抢，恰好一个成功，结果可按先后解释。"""
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 1)])
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def transferrer() -> None:
        barrier.wait()
        r = client.post("/mall/transfers", headers=MALL_HEADERS, json={
            "transfer_id": "T1", "from_store": S1, "to_store": S2,
            "lines": [{"sku_id": "K1", "quantity": 1}]})
        with lock:
            results.append(f"transfer:{r.status_code}")

    def booker() -> None:
        barrier.wait()
        r = client.post("/mall/reservations", headers=MALL_HEADERS, json={
            "reservation_id": "RV1", "expires_at": utc_later(3600),
            "threshold_cents": 0, "discount_cents": 0,
            "items": [{"sku_id": "K1", "quantity": 1,
                       "acceptable_stores": [S1]}]})
        with lock:
            results.append(f"book:{r.status_code}")

    threads = [threading.Thread(target=transferrer), threading.Thread(target=booker)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["book:201", "transfer:409"] or \
           sorted(results) == ["book:409", "transfer:201"], results


def test_concurrent_receive_same_op_no_double_count(client: TestClient) -> None:
    """同一操作号并发重试：库存只加一次；不同操作号并发抢同一批在途货，
    恰一个成功，总量不超在途。"""
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_transfer(client, "T1", [("K1", 2)])
    ship(client, S1_HEADERS, "T1")

    barrier = threading.Barrier(4)
    statuses: list[int] = []
    lock = threading.Lock()

    def same_op() -> None:
        barrier.wait()
        r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS,
                        json={"op_id": "OP-1",
                              "lines": [{"sku_id": "K1", "quantity": 1}]})
        with lock:
            statuses.append(r.status_code)

    threads = [threading.Thread(target=same_op) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert statuses == [200] * 4
    assert inventory_map(client)[(S2, "K1")] == 1  # 只加一次

    barrier2 = threading.Barrier(2)
    results: list[int] = []

    def racer(op_id: str) -> None:
        barrier2.wait()
        r = client.post("/store/transfers/T1/receive", headers=S2_HEADERS,
                        json={"op_id": op_id,
                              "lines": [{"sku_id": "K1", "quantity": 1}]})
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=racer, args=(f"OP-{n}",)) for n in (2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 在途只剩 1 件：恰一个成功
    assert sorted(results) == [200, 409]
    assert inventory_map(client)[(S2, "K1")] == 2
    assert get_transfer(client, "T1")["status"] == "settled"


def test_concurrent_ship_and_report_cut(client: TestClient) -> None:
    """发出与报量下调并发：无论谁先谁后，最终状态一定可解释。"""
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 2)])
    create_transfer(client, "T1", [("K1", 2)])
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def shipper() -> None:
        barrier.wait()
        r = client.post("/store/transfers/T1/ship", headers=S1_HEADERS)
        with lock:
            results.append(f"ship:{r.status_code}")

    def cutter() -> None:
        barrier.wait()
        # 报量下调到 1：若 ship 先生效则 1 可行；若报量先生效则侵占留货被拒
        r = client.put("/store/inventory", headers=S1_HEADERS,
                       json={"lines": [{"sku_id": "K1", "unsold_count": 1}]})
        with lock:
            results.append(f"cut:{r.status_code}")

    threads = [threading.Thread(target=shipper), threading.Thread(target=cutter)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["cut:200", "ship:200"] or \
           sorted(results) == ["cut:409", "ship:200"], results
    view = get_transfer(client, "T1")
    assert view["status"] == "shipped"
    stock = inventory_map(client)[(S1, "K1")]
    assert stock in (0, 1)  # 2-2=0（ship 先）或 1-1=0... 见下：两种顺序都不超发
    # 不变量：未售总数 + 在途 == 报量值（ship 后报量）或 == 2（报量先被拒）
    in_transit = line_of(view, "K1")["in_transit"]
    assert in_transit == 2


# ---------------------------------------------------------------- 持久化


def test_state_survives_restart_without_half_updates(client: TestClient) -> None:
    from app.db import DEFAULT_DB_PATH as db_path
    make_sku(client, "K1")
    report(client, S1_HEADERS, [("K1", 4)])
    create_transfer(client, "T1", [("K1", 3)])
    ship(client, S1_HEADERS, "T1")
    receive(client, S2_HEADERS, "T1", "OP-1", [("K1", 1)])

    # 模拟重启：全新连接重新打开同一 SQLite 文件
    from app.db import get_connection
    conn = get_connection(db_path)
    t = conn.execute(
        "SELECT status FROM transfers WHERE transfer_id = 'T1'").fetchone()
    assert t["status"] == "shipped"
    line = conn.execute(
        "SELECT * FROM transfer_lines WHERE transfer_id = 'T1' AND sku_id = 'K1'"
    ).fetchone()
    assert line["received"] == 1 and line["returned"] == 0 and line["lost"] == 0
    # 库存与单据一致：S1 4-3=1，S2 +1
    s1 = conn.execute(
        "SELECT unsold_count u FROM store_inventory "
        "WHERE store_id = 'S01' AND sku_id = 'K1'").fetchone()["u"]
    s2 = conn.execute(
        "SELECT unsold_count u FROM store_inventory "
        "WHERE store_id = 'S02' AND sku_id = 'K1'").fetchone()["u"]
    assert (s1, s2) == (1, 1)
    conn.close()

    # 重启后继续交接剩余在途货，整单结清
    do_return(client, S1_HEADERS, "T1", "OP-2", [("K1", 2)])
    view = get_transfer(client, "T1")
    assert view["status"] == "settled"
    assert inventory_map(client) == {(S1, "K1"): 3, (S2, "K1"): 1}
