"""匹配引擎单元测试：二部 b-匹配的可行/不可行场景与容量扣减语义。"""

from __future__ import annotations

from app.matching import Unit, is_globally_feasible, solve_sku


def _unit(rid: str, line: int, stores: list[str]) -> Unit:
    return Unit(key=(rid, line), acceptable_stores=tuple(stores))


def test_simple_match_and_capacity_limit() -> None:
    units = [_unit("R1", 1, ["S1"]), _unit("R2", 1, ["S1", "S2"])]
    # S1 容量 1、S2 容量 1：R1 必占 S1，R2 去 S2
    assignment = solve_sku(units, {"S1": 1, "S2": 1})
    assert assignment == {("R1", 1): "S1", ("R2", 1): "S2"}

    # S1 只有 1 且 R2 只接受 S1：无解（Hall 条件不满足）
    units2 = [_unit("R1", 1, ["S1"]), _unit("R2", 1, ["S1"])]
    assert solve_sku(units2, {"S1": 1, "S2": 1}) is None


def test_b_matching_multiple_units_per_store() -> None:
    units = [_unit("R", i, ["S1", "S2"]) for i in range(1, 5)]
    assignment = solve_sku(units, {"S1": 3, "S2": 1})
    assert assignment is not None and len(assignment) == 4
    counts: dict[str, int] = {}
    for store in assignment.values():
        counts[store] = counts.get(store, 0) + 1
    assert counts == {"S1": 3, "S2": 1}

    # 总容量不足
    assert solve_sku(units, {"S1": 2, "S2": 1}) is None


def test_zero_and_missing_capacity() -> None:
    units = [_unit("R1", 1, ["S1", "S2"])]
    assert solve_sku(units, {"S1": 0, "S2": 0}) is None
    assert solve_sku(units, {}) is None
    assert solve_sku([], {"S1": 0}) == {}


def test_global_feasibility_is_per_sku_independent() -> None:
    per_sku = {
        "K1": [_unit("R1", 1, ["S1"])],
        "K2": [_unit("R1", 2, ["S2"])],
    }
    caps = {"K1": {"S1": 1}, "K2": {"S2": 1}}
    assert is_globally_feasible(per_sku, caps) is True

    caps_bad = {"K1": {"S1": 1}, "K2": {"S2": 0}}
    assert is_globally_feasible(per_sku, caps_bad) is False


def test_reassignment_allowed_until_fixed() -> None:
    """规格场景：未固定门店的商品可以改配，只要全局有解就不能因碰巧占用而拒绝。"""
    # 三个单位都接受 S1/S2，任一店容量 2：存在多种分配，必有解
    units = [_unit("R", i, ["S1", "S2"]) for i in range(1, 4)]
    assignment = solve_sku(units, {"S1": 2, "S2": 2})
    assert assignment is not None and len(assignment) == 3
