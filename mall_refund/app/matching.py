"""预约可行性匹配引擎。

每个 SKU 的兑现问题是一个二部 b-匹配：

- 左侧：所有「有效预约」中需要该 SKU 且**尚未固定门店**的单位，每件需求 1；
- 右侧：各门店，容量为该店该 SKU 的未售实物总数，
  先扣除已固定/已备妥到该店的单位（这些是不可改配的硬占用）；
- 边：单位 → 它可接受的门店。

所有单位都能匹配到门店 ⇔ 存在一种方式同时兑现全部预约。
用 Dinic 最大流求解：最大流等于未固定单位总数即可行。

为什么逐 SKU 独立求解是完备的：门店容量按 (店, SKU) 分别上报、互不占用，
不同 SKU 之间没有共享资源约束，因此全局可行 ⇔ 每个 SKU 子问题可行。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass


class _Edge:
    __slots__ = ("to", "rev", "cap")

    def __init__(self, to: int, rev: int, cap: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap


class _Dinic:
    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[_Edge]] = [[] for _ in range(n)]
        self.level = [-1] * n
        self.it = [0] * n

    def add_edge(self, fr: int, to: int, cap: int) -> None:
        forward = _Edge(to, len(self.graph[to]), cap)
        backward = _Edge(fr, len(self.graph[fr]), 0)
        self.graph[fr].append(forward)
        self.graph[to].append(backward)

    def _bfs(self, source: int, sink: int) -> bool:
        self.level = [-1] * self.n
        self.level[source] = 0
        queue = [source]
        head = 0
        while head < len(queue):
            v = queue[head]
            head += 1
            for e in self.graph[v]:
                if e.cap > 0 and self.level[e.to] < 0:
                    self.level[e.to] = self.level[v] + 1
                    queue.append(e.to)
        return self.level[sink] >= 0

    def _dfs(self, v: int, sink: int, pushed: int) -> int:
        if v == sink:
            return pushed
        while self.it[v] < len(self.graph[v]):
            e = self.graph[v][self.it[v]]
            if e.cap > 0 and self.level[e.to] == self.level[v] + 1:
                d = self._dfs(e.to, sink, min(pushed, e.cap))
                if d > 0:
                    e.cap -= d
                    self.graph[e.to][e.rev].cap += d
                    return d
            self.it[v] += 1
        return 0

    def max_flow(self, source: int, sink: int) -> int:
        flow = 0
        inf = 10**18
        while self._bfs(source, sink):
            self.it = [0] * self.n
            while True:
                f = self._dfs(source, sink, inf)
                if f == 0:
                    break
                flow += f
        return flow


@dataclass(frozen=True)
class Unit:
    """一个未固定门店的商品单位。key 由服务层保证全局可区分。"""

    key: tuple[str, int]          # (reservation_id, line_no)
    acceptable_stores: tuple[str, ...]


def solve_sku(
    units: Sequence[Unit],
    capacity: dict[str, int],
) -> dict[tuple[str, int], str] | None:
    """求解单个 SKU 的匹配。

    ``capacity`` 已由调用方扣除固定/备妥件的硬占用。
    返回每个单位匹配到的门店；无法全部满足时返回 ``None``。
    """
    if not units:
        return {}

    stores = sorted({s for u in units for s in u.acceptable_stores})
    store_index = {s: i for i, s in enumerate(stores)}
    n_units = len(units)
    source = 0
    unit_base = 1
    store_base = unit_base + n_units
    sink = store_base + len(stores)
    dinic = _Dinic(sink + 1)

    for i, unit in enumerate(units):
        unit_node = unit_base + i
        dinic.add_edge(source, unit_node, 1)
        for s in unit.acceptable_stores:
            # 容量为 0 的门店也连边，cap=0 自然不通，简化建模
            dinic.add_edge(unit_node, store_base + store_index[s], 1)
    for i, s in enumerate(stores):
        dinic.add_edge(store_base + i, sink, max(0, capacity.get(s, 0)))

    flow = dinic.max_flow(source, sink)
    if flow < n_units:
        return None

    assignment: dict[tuple[str, int], str] = {}
    for i, unit in enumerate(units):
        unit_node = unit_base + i
        for e in dinic.graph[unit_node]:
            # 正向边 unit->store：残余容量为 0 表示该单位走了这条边
            if e.to >= store_base and e.to < sink and e.cap == 0:
                assignment[unit.key] = stores[e.to - store_base]
                break
    return assignment


def is_globally_feasible(
    per_sku_units: dict[str, list[Unit]],
    per_sku_capacity: dict[str, dict[str, int]],
) -> bool:
    """逐 SKU 判定全局可行性（SKU 之间无共享资源）。"""
    for sku_id, units in per_sku_units.items():
        if solve_sku(units, per_sku_capacity.get(sku_id, {})) is None:
            return False
    return True


def group_capacity(rows: Iterable[tuple[str, str, int]]) -> dict[str, dict[str, int]]:
    """把 (store_id, sku_id, unsold_count) 行整理成 {sku: {store: count}}。"""
    out: dict[str, dict[str, int]] = {}
    for store_id, sku_id, count in rows:
        out.setdefault(sku_id, {})[store_id] = count
    return out
