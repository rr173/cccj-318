"""8 线程随机混合压力测试：调拨开单/发出/交接与预约/报量并发后复核全局不变量。

运行（在项目根目录）：
    .venv/bin/python -I scripts/stress_transfers.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import datetime as dt
import random
import threading

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["MALL_REFUND_DB"] = _tmp.name
os.environ["MALL_ADMIN_KEY"] = "test-mall-key"
from fastapi.testclient import TestClient

from app.main import app

M = {"X-Mall-Key": "test-mall-key"}
H = {"S01": {"X-Store-Key": "store-S01-key"}, "S02": {"X-Store-Key": "store-S02-key"}}
STORES = ("S01", "S02")
INITIAL = {"S01": 6, "S02": 4}
SKUS = [f"K{k}" for k in range(5)]


def later(s):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=s)).isoformat()


errors = []
with TestClient(app) as c:
    for k in SKUS:
        assert c.post(f"/mall/skus/{k}", headers=M,
                      json={"name": f"n{k}", "price_cents": 1000}).status_code == 201
    for sid, n in INITIAL.items():
        c.put("/store/inventory", headers=H[sid],
              json={"lines": [{"sku_id": k, "unsold_count": n} for k in SKUS]})

    barrier = threading.Barrier(8)

    def worker(wid):
        barrier.wait()
        for i in range(30):
            sku = random.choice(SKUS)
            frm, to = random.sample(STORES, 2)
            tid = f"W{wid}-{i}"
            qty = random.randint(1, 2)
            # 1) 开调拨单（容量不足时 409 属正常）
            r = c.post("/mall/transfers", headers=M, json={
                "transfer_id": tid, "from_store": frm, "to_store": to,
                "lines": [{"sku_id": sku, "quantity": qty}]})
            if r.status_code not in (201, 409):
                errors.append(("create", r.status_code, r.text[:120])); return
            if r.status_code == 409:
                continue
            # 同号同内容重试必须幂等
            r2 = c.post("/mall/transfers", headers=M, json={
                "transfer_id": tid, "from_store": frm, "to_store": to,
                "lines": [{"sku_id": sku, "quantity": qty}]})
            if r2.status_code != 200:
                errors.append(("create-retry", r2.status_code, r2.text[:120])); return
            # 2) 发货店发出（重复发出幂等）
            rs = c.post(f"/store/transfers/{tid}/ship", headers=H[frm])
            if rs.status_code != 200:
                errors.append(("ship", rs.status_code, rs.text[:120])); return
            # 3) 随机分批交接，直到整单结清
            op = 0
            for _ in range(8):
                view = c.get(f"/mall/transfers/{tid}", headers=M).json()
                if view["status"] == "settled":
                    break
                in_transit = next(l["in_transit"] for l in view["lines"]
                                  if l["sku_id"] == sku)
                if in_transit == 0:
                    break
                op += 1
                n = random.randint(1, in_transit)
                kind = random.choice(["receive", "return", "loss"])
                body = {"op_id": f"{tid}-OP{op}",
                        "lines": [{"sku_id": sku, "quantity": n}]}
                if kind == "receive":
                    rr = c.post(f"/store/transfers/{tid}/receive",
                                headers=H[to], json=body)
                elif kind == "return":
                    rr = c.post(f"/store/transfers/{tid}/return",
                                headers=H[frm], json=body)
                else:
                    rr = c.post(f"/mall/transfers/{tid}/loss", headers=M, json=body)
                # 与其他线程的交接并发时，在途不足被拒（409）属正常
                if rr.status_code not in (200, 409):
                    errors.append((kind, rr.status_code, rr.text[:120])); return
            # 4) 穿插一个预约（容量被调拨挤压，409 属正常）
            rv = c.post("/mall/reservations", headers=M, json={
                "reservation_id": f"RV-{tid}", "expires_at": later(600),
                "threshold_cents": 0, "discount_cents": 0,
                "items": [{"sku_id": sku, "quantity": 1,
                           "acceptable_stores": list(STORES)}]})
            if rv.status_code not in (201, 409):
                errors.append(("reserve", rv.status_code, rv.text[:120])); return

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # ---------------- 不变量复核 ----------------
    from app.db import get_connection
    conn = get_connection()

    # 不变量 1：交接明细合计 == 调拨行去向累计（操作幂等，无重复入账）
    bad = conn.execute(
        "SELECT tl.transfer_id, tl.sku_id FROM transfer_lines tl "
        "WHERE tl.received != COALESCE((SELECT SUM(ol.quantity) "
        "  FROM transfer_op_lines ol JOIN transfer_ops o "
        "  ON o.transfer_id = ol.transfer_id AND o.op_id = ol.op_id "
        "  WHERE ol.transfer_id = tl.transfer_id AND ol.sku_id = tl.sku_id "
        "  AND o.op_type = 'receive'), 0) "
        "OR tl.returned != COALESCE((SELECT SUM(ol.quantity) "
        "  FROM transfer_op_lines ol JOIN transfer_ops o "
        "  ON o.transfer_id = ol.transfer_id AND o.op_id = ol.op_id "
        "  WHERE ol.transfer_id = tl.transfer_id AND ol.sku_id = tl.sku_id "
        "  AND o.op_type = 'return'), 0) "
        "OR tl.lost != COALESCE((SELECT SUM(ol.quantity) "
        "  FROM transfer_op_lines ol JOIN transfer_ops o "
        "  ON o.transfer_id = ol.transfer_id AND o.op_id = ol.op_id "
        "  WHERE ol.transfer_id = tl.transfer_id AND ol.sku_id = tl.sku_id "
        "  AND o.op_type = 'loss'), 0)").fetchall()
    if bad:
        errors.append(("op-sum-mismatch", [dict(r) for r in bad][:3]))

    # 不变量 2：一件只能一种去向，且结清状态与在途件数一致
    bad = conn.execute(
        "SELECT transfer_id, sku_id FROM transfer_lines "
        "WHERE received + returned + lost > quantity").fetchall()
    if bad:
        errors.append(("double-destination", [dict(r) for r in bad][:3]))
    bad = conn.execute(
        "SELECT t.transfer_id FROM transfers t WHERE t.status = 'settled' "
        "AND EXISTS (SELECT 1 FROM transfer_lines l "
        "  WHERE l.transfer_id = t.transfer_id "
        "  AND l.received + l.returned + l.lost < l.quantity)").fetchall()
    if bad:
        errors.append(("settled-with-intransit", [dict(r) for r in bad][:3]))

    # 不变量 3（分量恒等）：每店每 SKU
    #   当前未售 == 初始报量 − 本店发出 + 本店收到 + 本店退回 − 本店已售
    for sku in SKUS:
        for sid in STORES:
            unsold = conn.execute(
                "SELECT unsold_count u FROM store_inventory "
                "WHERE store_id = ? AND sku_id = ?", (sid, sku)).fetchone()
            unsold = unsold["u"] if unsold else 0
            shipped_out = conn.execute(
                "SELECT COALESCE(SUM(l.quantity),0) q FROM transfer_lines l "
                "JOIN transfers t ON t.transfer_id = l.transfer_id "
                "WHERE t.from_store = ? AND l.sku_id = ? "
                "AND t.status IN ('shipped','settled')", (sid, sku)).fetchone()["q"]
            received_in = conn.execute(
                "SELECT COALESCE(SUM(l.received),0) q FROM transfer_lines l "
                "JOIN transfers t ON t.transfer_id = l.transfer_id "
                "WHERE t.to_store = ? AND l.sku_id = ?", (sid, sku)).fetchone()["q"]
            returned_in = conn.execute(
                "SELECT COALESCE(SUM(l.returned),0) q FROM transfer_lines l "
                "JOIN transfers t ON t.transfer_id = l.transfer_id "
                "WHERE t.from_store = ? AND l.sku_id = ?", (sid, sku)).fetchone()["q"]
            sold = conn.execute(
                "SELECT COUNT(*) c FROM order_items WHERE store_id = ? AND name = ?",
                (sid, f"n{sku}")).fetchone()["c"]
            expect = INITIAL[sid] - shipped_out + received_in + returned_in - sold
            if unsold != expect:
                errors.append(("balance", sku, sid, unsold, expect))

    # 不变量 4：open 调拨留货硬占用下，全部有效预约仍可同时兑现
    from app.matching import Unit, solve_sku
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for sku in SKUS:
        stock = {r["store_id"]: r["unsold_count"] for r in conn.execute(
            "SELECT store_id, unsold_count FROM store_inventory WHERE sku_id = ?",
            (sku,))}
        hard = {r["store_id"]: r["cnt"] for r in conn.execute(
            "SELECT ri.store_id, COUNT(*) cnt FROM reservation_items ri "
            "JOIN reservations r ON r.reservation_id = ri.reservation_id "
            "WHERE ri.sku_id = ? AND r.status = 'active' AND r.expires_at > ? "
            "AND ri.store_id IS NOT NULL GROUP BY ri.store_id", (sku, now))}
        hold = {r["from_store"]: r["cnt"] for r in conn.execute(
            "SELECT t.from_store, SUM(l.quantity) cnt FROM transfer_lines l "
            "JOIN transfers t ON t.transfer_id = l.transfer_id "
            "WHERE l.sku_id = ? AND t.status = 'open' "
            "GROUP BY t.from_store", (sku,))}
        caps = {sid: stock.get(sid, 0) - hard.get(sid, 0) - hold.get(sid, 0)
                for sid in STORES}
        if any(v < 0 for v in caps.values()):
            errors.append(("negative-capacity", sku, caps))
        units = []
        for hr in conn.execute(
                "SELECT ri.reservation_id, ri.line_no FROM reservation_items ri "
                "JOIN reservations r ON r.reservation_id = ri.reservation_id "
                "WHERE ri.sku_id = ? AND r.status = 'active' AND r.expires_at > ? "
                "AND ri.store_id IS NULL", (sku, now)).fetchall():
            stores = tuple(x["store_id"] for x in conn.execute(
                "SELECT store_id FROM reservation_item_stores "
                "WHERE reservation_id = ? AND line_no = ?",
                (hr["reservation_id"], hr["line_no"])))
            units.append(Unit(key=(hr["reservation_id"], hr["line_no"]),
                              acceptable_stores=stores))
        if units and solve_sku(units, caps) is None:
            errors.append(("infeasible-held", sku, caps, len(units)))
    conn.close()

print("errors:", errors[:5])
print("RESULT:", "OK" if not errors else "FAIL")
sys.exit(1 if errors else 0)
