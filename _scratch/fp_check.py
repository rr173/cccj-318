import sys; sys.path.insert(0, "/workspace/mall_refund")
from app.schemas import ReservationCreateIn
from app.reservations import _reservation_fingerprint, to_utc_text
from datetime import datetime, timezone, timedelta

exp = datetime.now(timezone.utc) + timedelta(hours=1)
base = dict(reservation_id="R", expires_at=exp, threshold_cents=0, discount_cents=0)
p1 = ReservationCreateIn(**base, items=[
    {"sku_id": "K", "quantity": 1, "acceptable_stores": ["S1", "S2"]}])
p2 = ReservationCreateIn(**base, items=[
    {"sku_id": "K", "quantity": 1, "acceptable_stores": ["S2", "S1"]}])  # 门店顺序不同
p3 = ReservationCreateIn(**base, items=[
    {"sku_id": "K", "quantity": 2, "acceptable_stores": ["S1"]}])         # 数量不同
t = to_utc_text(exp)
f1, f2, f3 = (_reservation_fingerprint(p, t) for p in (p1, p2, p3))
print("store order irrelevant:", f1 == f2)
print("quantity matters:", f1 != f3)
assert f1 == f2 and f1 != f3
print("FP OK")
