import os, tempfile, datetime
import sys; sys.path.insert(0, "/workspace/mall_refund")
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False); _tmp.close()
os.environ["MALL_REFUND_DB"] = _tmp.name
os.environ["MALL_ADMIN_KEY"] = "test-mall-key"

from fastapi.testclient import TestClient
from app.main import app

M = {"X-Mall-Key": "test-mall-key"}
S1 = {"X-Store-Key": "store-S01-key"}
S2 = {"X-Store-Key": "store-S02-key"}

with TestClient(app) as c:
    # SKU
    r = c.post("/mall/skus/K1", headers=M, json={"name": "鞋", "price_cents": 3000})
    assert r.status_code == 201, r.text
    r = c.put("/mall/skus/K1", headers=M, json={"name": "鞋X", "price_cents": 3500})
    assert r.status_code == 200, r.text
    # 报量
    r = c.put("/store/inventory", headers=S1, json={"lines": [{"sku_id": "K1", "unsold_count": 1}]})
    assert r.status_code == 200, r.text
    r = c.put("/store/inventory", headers=S2, json={"lines": [{"sku_id": "K1", "unsold_count": 1}]})
    assert r.status_code == 200, r.text
    # 预约：2 件 K1，件1 接受 S1/S2，件2 只接受 S1，满 5000 减 500
    exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1)).isoformat()
    body = {
        "reservation_id": "RV1", "expires_at": exp,
        "threshold_cents": 5000, "discount_cents": 500,
        "items": [
            {"sku_id": "K1", "quantity": 1, "acceptable_stores": ["S01", "S02"]},
            {"sku_id": "K1", "quantity": 1, "acceptable_stores": ["S01"]},
        ],
    }
    r = c.post("/mall/reservations", headers=M, json=body)
    assert r.status_code == 201, r.text
    rv = r.json()
    assert rv["payable_cents"] == 6500, rv  # 3500*2 - 500
    assert {len(i["acceptable_stores"]) for i in rv["items"]} == {1, 2}
    # 同内容重试幂等
    r2 = c.post("/mall/reservations", headers=M, json=body)
    assert r2.status_code == 200 and r2.json()["reservation_id"] == "RV1"
    # 不同内容冲突
    body3 = dict(body); body3["discount_cents"] = 1
    r3 = c.post("/mall/reservations", headers=M, json=body3)
    assert r3.status_code == 409, r3.text
    # 超卖预约被拒（S1 只有 2，再来一个只接受 S1 的单件预约可行？S1=2 已被需求: 件2(S1)+件1可选; 总需求3，容量 S1=2,S2=1 可行。构造不可行：只接受 S2 两件）
    body_bad = {
        "reservation_id": "RV-BAD", "expires_at": exp,
        "threshold_cents": 0, "discount_cents": 0,
        "items": [{"sku_id": "K1", "quantity": 2, "acceptable_stores": ["S02"]}],
    }
    rb = c.post("/mall/reservations", headers=M, json=body_bad)
    assert rb.status_code == 409, rb.text
    # 自动固定（全局流）：件2 必须 S1，件1 应落到 S2
    r = c.post("/mall/reservations/RV1/fix", headers=M, json={})
    assert r.status_code == 200, r.text
    fixed = {i["line_no"]: i["store_id"] for i in r.json()["items"]}
    assert fixed == {1: "S02", 2: "S01"}, fixed
    # 重取同一份清单
    r = c.post("/mall/reservations/RV1/fix", headers=M, json={})
    assert {i["line_no"]: i["store_id"] for i in r.json()["items"]} == fixed
    # 门店隔离：S1 只见 1 件，S2 只见 1 件
    s1v = c.get("/store/reservations", headers=S1).json()
    s2v = c.get("/store/reservations", headers=S2).json()
    assert len(s1v) == 1 and s1v[0]["line_no"] == 2
    assert len(s2v) == 1 and s2v[0]["line_no"] == 1
    # S1 不能备妥 S2 的件
    r = c.post("/store/reservations/RV1/items/1/ready", headers=S1)
    assert r.status_code == 404, r.text
    # 备妥
    assert c.post("/store/reservations/RV1/items/1/ready", headers=S2).status_code == 200
    assert c.post("/store/reservations/RV1/items/2/ready", headers=S1).status_code == 200
    # 重复备妥幂等
    assert c.post("/store/reservations/RV1/items/2/ready", headers=S1).status_code == 200
    # 金额不符拒绝
    r = c.post("/mall/reservations/RV1/complete", headers=M, json={"paid_cents": 1})
    assert r.status_code == 400, r.text
    # 成交
    r = c.post("/mall/reservations/RV1/complete", headers=M, json={"paid_cents": 6500})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed" and r.json()["order_id"] == "RO-RV1"
    # 成交重试：同金额幂等同订单
    r = c.post("/mall/reservations/RV1/complete", headers=M, json={"paid_cents": 6500})
    assert r.status_code == 200 and r.json()["order_id"] == "RO-RV1"
    # 矛盾金额
    r = c.post("/mall/reservations/RV1/complete", headers=M, json={"paid_cents": 6501})
    assert r.status_code == 409, r.text
    # 库存已扣：S1 剩 1，S2 剩 0
    inv = {x["store_id"] + x["sku_id"]: x["unsold_count"] for x in c.get("/mall/inventory", headers=M).json()}
    assert inv == {"S01K1": 0, "S02K1": 0}, inv
    # 生成的普通订单可走原核账/收款查询（已收款）
    o = c.get("/mall/orders/RO-RV1/reconciliation", headers=M)
    assert o.status_code == 200 and o.json()["paid_cents"] == 6500
    oi = c.get("/store/items", headers=S1).json()
    assert any(i["order_id"] == "RO-RV1" for i in oi)
    # 成交后不能撤销
    r = c.post("/mall/reservations/RV1/cancel", headers=M)
    assert r.status_code == 409
print("SMOKE OK")
