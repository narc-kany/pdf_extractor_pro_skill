"""Generic DAG compiler: Kahn layering, critical path, SCC cycle breaking.

Used for two graphs:
  * the per-document job DAG (fetch -> extract -> verify -> emit -> sink), and
  * the per-page reading-order DAG over bounding boxes (``features.layout_topology``).

Kahn's algorithm: repeatedly remove zero in-degree vertices. The graph is a strict DAG
iff all |V| vertices are removed. For reading order a *deterministic* total order is
obtained by always removing the zero in-degree vertex with the smallest tie-break key
(min-heap), so identical input always yields the identical order pi = (v_1..v_n).

Cycle breaking (``break_cycles``): strongly connected components are found with
Tarjan's algorithm; inside each SCC the Eades-Lin-Smyth greedy heuristic yields a vertex
sequence whose backward arcs form a (near-minimum weight) feedback arc set. Those arcs
are removed and reported; acyclicity is then re-verified with Kahn.
"""
from __future__ import annotations

import heapq
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Final, Iterable, Mapping, Sequence, TypeAlias

__all__ = [
    "DAGCompilationError",
    "CyclicDependencyError",
    "DanglingDependencyError",
    "DuplicateNodeError",
    "DagNode",
    "CompiledDAG",
    "TopoResult",
    "compile_dag",
    "kahn_order",
    "is_acyclic",
    "strongly_connected_components",
    "break_cycles",
    "topo_order_weighted",
]

Vertex: TypeAlias = Any  # any hashable vertex id (str for job DAGs, int for layout blocks)
Edge: TypeAlias = tuple[Vertex, Vertex]
MAX_NODES: Final = 100_000


class DAGCompilationError(Exception):
    """Base class for DAG compilation failures."""


class CyclicDependencyError(DAGCompilationError):
    def __init__(self, cycle: Sequence[Vertex]) -> None:
        self.cycle = tuple(cycle)
        super().__init__("cycle detected: " + " -> ".join(map(str, self.cycle)))


class DanglingDependencyError(DAGCompilationError):
    def __init__(self, node: Vertex, missing: Vertex) -> None:
        self.node, self.missing = node, missing
        super().__init__(f"node {node!r} depends on unknown node {missing!r}")


class DuplicateNodeError(DAGCompilationError):
    def __init__(self, node: Vertex) -> None:
        self.node = node
        super().__init__(f"duplicate node id {node!r}")


@dataclass(frozen=True)
class DagNode:
    id: str
    deps: tuple[str, ...] = ()
    cost_ms: float = 1.0


@dataclass(frozen=True)
class CompiledDAG:
    waves: tuple[tuple[str, ...], ...]
    order: tuple[str, ...]
    critical_path: tuple[str, ...]
    critical_cost_ms: float


@dataclass(frozen=True)
class TopoResult:
    order: tuple[Vertex, ...]
    removed_edges: tuple[Edge, ...]
    acyclic_verified: bool
    sccs_broken: int = 0
    details: dict[str, int] = field(default_factory=dict)


def _adjacency(vertices: Iterable[Vertex], edges: Iterable[Edge]) -> tuple[dict[Vertex, list[Vertex]], dict[Vertex, int]]:
    adj: dict[Vertex, list[Vertex]] = {v: [] for v in vertices}
    indeg: dict[Vertex, int] = {v: 0 for v in adj}
    for a, b in edges:
        adj[a].append(b)
        indeg[b] += 1
    return adj, indeg


def kahn_order(
    vertices: Sequence[Vertex],
    edges: Iterable[Edge],
    key: Callable[[Vertex], object] | None = None,
) -> tuple[list[Vertex], list[Vertex]]:
    """Kahn's algorithm. Returns (order, remaining); ``remaining`` is empty iff acyclic.

    With ``key`` the next vertex is always the ready vertex of smallest key (deterministic).
    """
    adj, indeg = _adjacency(vertices, edges)
    index = {v: i for i, v in enumerate(vertices)}
    kf = key if key is not None else (lambda v: index[v])
    heap: list[tuple[object, int, Vertex]] = []
    for v in vertices:
        if indeg[v] == 0:
            heapq.heappush(heap, (kf(v), index[v], v))
    order: list[Vertex] = []
    while heap:
        _, _, v = heapq.heappop(heap)
        order.append(v)
        for w in adj[v]:
            indeg[w] -= 1
            if indeg[w] == 0:
                heapq.heappush(heap, (kf(w), index[w], w))
    remaining = [v for v in vertices if indeg[v] > 0]
    return order, remaining


def is_acyclic(vertices: Sequence[Vertex], edges: Iterable[Edge]) -> bool:
    return not kahn_order(vertices, list(edges))[1]


def _find_cycle(vertices: Sequence[Vertex], edges: Sequence[Edge]) -> list[Vertex]:
    adj: dict[Vertex, list[Vertex]] = defaultdict(list)
    for a, b in edges:
        adj[a].append(b)
    color: dict[Vertex, int] = {}
    parent: dict[Vertex, Vertex | None] = {}
    for root in vertices:
        if color.get(root):
            continue
        stack: list[tuple[Vertex, int]] = [(root, 0)]
        color[root] = 1
        parent[root] = None
        while stack:
            v, i = stack.pop()
            if i < len(adj[v]):
                stack.append((v, i + 1))
                w = adj[v][i]
                if color.get(w, 0) == 0:
                    color[w] = 1
                    parent[w] = v
                    stack.append((w, 0))
                elif color[w] == 1:
                    cyc = [w]
                    cur: Vertex | None = v
                    while cur is not None and cur != w:
                        cyc.append(cur)
                        cur = parent[cur]
                    cyc.append(w)
                    return list(reversed(cyc))
            else:
                color[v] = 2
    return []


def compile_dag(nodes: Sequence[DagNode], *, max_nodes: int = MAX_NODES) -> CompiledDAG:
    """Compile the job DAG into execution waves and the weighted critical path."""
    if len(nodes) > max_nodes:
        raise DAGCompilationError(f"{len(nodes)} nodes exceeds limit {max_nodes}")
    ids: list[str] = []
    seen: set[str] = set()
    for n in nodes:
        if n.id in seen:
            raise DuplicateNodeError(n.id)
        seen.add(n.id)
        ids.append(n.id)
    edges: list[Edge] = []
    for n in nodes:
        for d in n.deps:
            if d not in seen:
                raise DanglingDependencyError(n.id, d)
            edges.append((d, n.id))
    order, remaining = kahn_order(ids, edges)
    if remaining:
        raise CyclicDependencyError(_find_cycle(remaining, [e for e in edges if e[0] in remaining and e[1] in remaining]))
    cost = {n.id: n.cost_ms for n in nodes}
    deps = {n.id: n.deps for n in nodes}
    level: dict[str, int] = {}
    best: dict[str, float] = {}
    pred: dict[str, str | None] = {}
    for v in order:
        ds = deps[v]
        level[v] = 1 + max((level[d] for d in ds), default=-1)
        if ds:
            p = max(ds, key=lambda d: best[d])
            best[v], pred[v] = best[p] + cost[v], p
        else:
            best[v], pred[v] = cost[v], None
    waves: dict[int, list[str]] = defaultdict(list)
    for v in order:
        waves[level[v]].append(v)
    tail = max(order, key=lambda v: best[v]) if order else None
    path: list[str] = []
    while tail is not None:
        path.append(tail)
        tail = pred[tail]
    return CompiledDAG(
        waves=tuple(tuple(waves[k]) for k in sorted(waves)),
        order=tuple(order),
        critical_path=tuple(reversed(path)),
        critical_cost_ms=max(best.values(), default=0.0),
    )


def strongly_connected_components(vertices: Sequence[Vertex], edges: Iterable[Edge]) -> list[list[Vertex]]:
    """Iterative Tarjan SCC (no recursion limit issues)."""
    adj: dict[Vertex, list[Vertex]] = {v: [] for v in vertices}
    for a, b in edges:
        adj[a].append(b)
    index_of: dict[Vertex, int] = {}
    low: dict[Vertex, int] = {}
    on_stack: set[Vertex] = set()
    stack: list[Vertex] = []
    result: list[list[Vertex]] = []
    counter = 0
    for root in vertices:
        if root in index_of:
            continue
        work: list[tuple[Vertex, int]] = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                index_of[v] = low[v] = counter
                counter += 1
                stack.append(v)
                on_stack.add(v)
            recurse = False
            nbrs = adj[v]
            for j in range(i, len(nbrs)):
                w = nbrs[j]
                if w not in index_of:
                    work.append((v, j + 1))
                    work.append((w, 0))
                    recurse = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index_of[w])
            if recurse:
                continue
            if low[v] == index_of[v]:
                comp: list[Vertex] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                result.append(comp)
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
    return result


def _els_sequence(comp: Sequence[Vertex], weights: Mapping[Edge, float]) -> list[Vertex]:
    """Eades-Lin-Smyth vertex sequence for one SCC (weighted degrees)."""
    members = set(comp)
    out_w: dict[Vertex, float] = defaultdict(float)
    in_w: dict[Vertex, float] = defaultdict(float)
    outs: dict[Vertex, list[Vertex]] = defaultdict(list)
    ins: dict[Vertex, list[Vertex]] = defaultdict(list)
    for (a, b), w in weights.items():
        if a in members and b in members and a != b:
            out_w[a] += w
            in_w[b] += w
            outs[a].append(b)
            ins[b].append(a)
    remaining = set(comp)
    left: list[Vertex] = []
    right: deque[Vertex] = deque()

    def drop(v: Vertex) -> None:
        remaining.discard(v)
        for b in outs[v]:
            if b in remaining:
                in_w[b] -= weights[(v, b)]
        for a in ins[v]:
            if a in remaining:
                out_w[a] -= weights[(a, v)]

    ordered = sorted(comp, key=repr)
    while remaining:
        progressed = True
        while progressed:
            progressed = False
            for v in ordered:
                if v in remaining and all(b not in remaining for b in outs[v]):
                    right.appendleft(v)
                    drop(v)
                    progressed = True
            for v in ordered:
                if v in remaining and all(a not in remaining for a in ins[v]):
                    left.append(v)
                    drop(v)
                    progressed = True
        if remaining:
            v = max((u for u in ordered if u in remaining), key=lambda u: (out_w[u] - in_w[u], repr(u)))
            left.append(v)
            drop(v)
    return left + list(right)


def break_cycles(
    vertices: Sequence[Vertex], weights: Mapping[Edge, float]
) -> tuple[list[Edge], list[Edge], int]:
    """Remove a feedback arc set. ``weights`` maps edge -> strength (higher = keep).

    Returns (kept_edges, removed_edges, number_of_sccs_broken). Self-loops are removed.
    """
    edges = list(weights)
    removed: list[Edge] = [e for e in edges if e[0] == e[1]]
    work = {e: w for e, w in weights.items() if e[0] != e[1]}
    broken = 0
    for comp in strongly_connected_components(vertices, work):
        if len(comp) < 2:
            continue
        broken += 1
        seq = _els_sequence(comp, work)
        pos = {v: i for i, v in enumerate(seq)}
        for (a, b) in list(work):
            if a in pos and b in pos and pos[a] > pos[b]:
                removed.append((a, b))
                del work[(a, b)]
    return list(work), removed, broken


def topo_order_weighted(
    vertices: Sequence[Vertex],
    weights: Mapping[Edge, float],
    key: Callable[[Vertex], object] | None = None,
) -> TopoResult:
    """Deterministic total order of a possibly cyclic weighted precedence graph.

    1. If cyclic, break cycles (Tarjan SCC + Eades-Lin-Smyth), recording removed arcs.
    2. Verify strict acyclicity with Kahn's algorithm (Rule 3). Raises
       :class:`CyclicDependencyError` if verification still fails (cannot happen unless
       the heuristic is buggy; it is a hard invariant).
    3. Emit the order via Kahn with a min-heap on ``key``.
    """
    verts = list(vertices)
    kept, removed, broken = break_cycles(verts, weights)
    order, remaining = kahn_order(verts, kept, key)
    if remaining:
        raise CyclicDependencyError(_find_cycle(remaining, [e for e in kept if e[0] in remaining and e[1] in remaining]))
    return TopoResult(
        order=tuple(order),
        removed_edges=tuple(removed),
        acyclic_verified=True,
        sccs_broken=broken,
        details={"vertices": len(verts), "edges_kept": len(kept), "edges_removed": len(removed)},
    )
