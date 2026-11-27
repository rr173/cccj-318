"""8 线程随机混合压力测试：并发预约/固定/备妥/成交后复核全局不变量。

运行（在项目根目录）：
    .venv/bin/python -I scripts/stress_reservations.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import datetime as dt
import threading
import random

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["MALL_REFUND_DB"] = _tmp.name
os.environ["MALL_ADMIN_KEY"] = "test-mall-key"
from fastapi.testclient import TestClient

from app.main import app

M = {"X-Mall-Key": "test-mall-key"}
H = {"S01": {"X-Store-Key": "store-S01-key"}, "S02": {"X-Store-Key": "store-S02-key"}}

def later(s): return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=s)).isoformat()

errors = []
with TestClient(app) as c:
    for k in range(5):
        assert c.post(f"/mall/skus/K{k}", headers=M, json={"name": f"k{k}", "price_cents": 1000}).status_code == 201
    # S01: 每个 SKU 3 件；S02: 每个 SKU 2 件
    for sid, n in (("S01", 3), ("S02", 2)):
        c.put("/store/inventory", headers=H[sid],
              json={"lines": [{"sku_id": f"K{k}", "unsold_count": n} for k in range(5)]})

    barrier = threading.Barrier(8)
    def worker(wid):
        barrier.wait()
        for i in range(40):
            rid = f"W{wid}-{i}"
            sku = f"K{random.randrange(5)}"
            stores = random.choice([["S01"], ["S02"], ["S01", "S02"]])
            r = c.post("/mall/reservations", headers=M, json={
                "reservation_id": rid, "expires_at": later(600),
                "threshold_cents": 0, "discount_cents": 0,
                "items": [{"sku_id": sku, "quantity": 1, "acceptable_stores": stores}]})
            if r.status_code not in (201, 409):
                errors.append(("create", r.status_code, r.text[:120])); return
            if r.status_code == 409:
                continue
            # 一半自动固定、一半手工固定
            if random.random() < 0.5:
                rf = c.post(f"/mall/reservations/{rid}/fix", headers=M, json={})
            else:
                rf = c.post(f"/mall/reservations/{rid}/fix", headers=M,
                            json={"assignments": [{"line_no": 1, "store_id": random.choice(stores)}]})
            if rf.status_code not in (200, 409):
                errors.append(("fix", rf.status_code, rf.text[:120])); return
            if rf.status_code == 409:
                continue
            store = rf.json()["items"][0]["store_id"]
            rr = c.post(f"/store/reservations/{rid}/items/1/ready", headers=H[store])
            if rr.status_code != 200:
                errors.append(("ready", rr.status_code, rr.text[:120])); return
            rc = c.post(f"/mall/reservations/{rid}/complete", headers=M, json={"paid_cents": 1000})
            if rc.status_code != 200:
                errors.append(("complete", rc.status_code, rc.text[:120])); return

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()

    # 不变量 1：每个 SKU 的有效承诺数 + 已成交扣减数 == 初始库存
    from app.db import get_connection
    conn = get_connection()
    for k in range(5):
        stock = dict((r["store_id"], r["unsold_count"]) for r in conn.execute(
            "SELECT store_id, unsold_count FROM store_inventory WHERE sku_id = ?", (f"K{k}",)))
        sold = dict((r["store_id"], r["cnt"]) for r in conn.execute(
            "SELECT store_id, COUNT(*) cnt FROM order_items WHERE name = ? GROUP BY store_id", (f"k{k}",)))
        active = dict((r["store_id"], r["cnt"]) for r in conn.execute(
            "SELECT ri.store_id, COUNT(*) cnt FROM reservation_items ri "
            "JOIN reservations r ON r.reservation_id = ri.reservation_id "
            "WHERE ri.sku_id = ? AND r.status = 'active' AND ri.store_id IS NOT NULL GROUP BY ri.store_id",
            (f"K{k}",)))
        for sid, initial in (("S01", 3), ("S02", 2)):
            if stock.get(sid, initial) + sold.get(sid, 0) + active.get(sid, 0) != initial:
                errors.append(("invariant-fixed", k, sid, stock, sold, active))
        # 未固定单位必须仍存在全局可行匹配（用生产匹配引擎复核）
        from app.matching import Unit, solve_sku
        held_rows = conn.execute(
            "SELECT ri.reservation_id, ri.line_no FROM reservation_items ri "
            "JOIN reservations r ON r.reservation_id = ri.reservation_id "
            "WHERE ri.sku_id = ? AND r.status = 'active' AND ri.store_id IS NULL", (f"K{k}",)).fetchall()
        units = []
        for hr in held_rows:
            stores = tuple(x["store_id"] for x in conn.execute(
                "SELECT store_id FROM reservation_item_stores WHERE reservation_id = ? AND line_no = ?",
                (hr["reservation_id"], hr["line_no"])))
            units.append(Unit(key=(hr["reservation_id"], hr["line_no"]), acceptable_stores=stores))
        # 容量需扣除同 SKU 的固定硬占用
        hard = dict((r["store_id"], r["cnt"]) for r in conn.execute(
            "SELECT ri.store_id, COUNT(*) cnt FROM reservation_items ri "
            "JOIN reservations r ON r.reservation_id = ri.reservation_id "
            "WHERE ri.sku_id = ? AND r.status = 'active' AND ri.store_id IS NOT NULL GROUP BY ri.store_id",
            (f"K{k}",)))
        caps = {sid: stock.get(sid, 0) - hard.get(sid, 0) for sid in ("S01", "S02")}
        if units and solve_sku(units, caps) is None:
            errors.append(("infeasible-held", f"K{k}", caps, len(units)))
        if any(v < 0 for v in caps.values()):
            errors.append(("negative-capacity", f"K{k}", caps))
    # 不变量 2：所有成交订单都已收款且金额一致
    bad_orders = conn.execute(
        "SELECT order_id FROM orders WHERE paid_cents IS NULL OR paid_cents != payable_cents").fetchall()
    conn.close()
    if bad_orders:
        errors.append(("unpaid-order", [dict(r) for r in bad_orders]))

print("errors:", errors[:5])
print("RESULT:", "OK" if not errors else "FAIL")
sys.exit(1 if errors else 0)
