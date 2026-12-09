"""Layered (Sugiyama-style) graph layout.

Steps: break cycles (Eades greedy), assign layers (longest path, then pull
nodes down next to their children), insert dummy nodes for long edges, reduce
crossings (barycenter sweeps + adjacent transposition), then assign x
coordinates by repeatedly solving a 1-D quadratic placement per layer with
pool-adjacent-violators, which keeps long edges straight and parents centred
over children.

Units are up to the caller: the web UI uses pixels, the terminal UI uses
character cells.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field


@dataclass(slots=True)
class LNode:
    id: str | None  # None for dummy nodes
    w: float
    layer: int = 0
    order: int = 0
    x: float = 0.0
    dummy: bool = False
    edge: int = -1  # for dummies: index of the edge they belong to
    up: list = field(default_factory=list)  # neighbours in layer-1: (LNode, weight)
    down: list = field(default_factory=list)  # neighbours in layer+1


@dataclass
class LayoutResult:
    layers: list  # list[list[LNode]] in left-to-right order
    nodes: dict  # id -> LNode
    chains: list  # per input edge: list[LNode] top -> bottom, or None (self loop)
    reversed: list  # per input edge: True when the logical direction points up
    width: float
    layer_count: int


def layout(node_ids, widths, edges, *, gap=3.0, dummy_gap=1.0, dummy_w=1.0, comp_gap=6.0,
           iterations=24, order_hint=None, weak=None) -> LayoutResult:
    """Lay out a directed graph.

    node_ids: iterable of ids. widths: id -> width. edges: list of (src, dst) in
    layout direction (src ends up above dst). order_hint: id -> sortable key used
    for the initial order so related nodes start next to each other. weak: set of
    edge indices that must not decide which way a cycle is broken (they still
    take part in layering, oriented to agree with the strong edges).
    """
    node_ids = list(dict.fromkeys(node_ids))
    idset = set(node_ids)
    edges = [(s, t) for (s, t) in edges]
    hint = order_hint or {}
    weak = weak or set()

    # Weakly connected components.
    parent = {v: v for v in node_ids}

    def find(v):
        while parent[v] != v:
            parent[v] = parent[parent[v]]
            v = parent[v]
        return v

    for s, t in edges:
        if s in idset and t in idset and s != t:
            a, b = find(s), find(t)
            if a != b:
                parent[a] = b
    comps = defaultdict(list)
    for v in node_ids:
        comps[find(v)].append(v)
    comp_edges = defaultdict(list)
    for idx, (s, t) in enumerate(edges):
        if s in idset and t in idset:
            comp_edges[find(s)].append(idx)

    big = [c for c in comps.values() if len(c) > 1]
    singles = [c[0] for c in comps.values() if len(c) == 1]
    big.sort(key=lambda c: (-len(c), min(str(hint.get(v, v)) for v in c)))

    all_nodes: dict[str, LNode] = {}
    chains: list = [None] * len(edges)
    rev_flags: list = [False] * len(edges)
    global_layers: dict[int, list] = defaultdict(list)
    offset = 0.0
    max_layer = 0

    for comp in big:
        root = find(comp[0])
        res = _layout_component(comp, widths, edges, comp_edges[root], gap, dummy_gap, dummy_w, iterations, hint, weak)
        lnodes, layers, cchains, crev = res
        minx = min(n.x - n.w / 2 for layer in layers for n in layer)
        maxx = max(n.x + n.w / 2 for layer in layers for n in layer)
        shift = offset - minx
        for layer in layers:
            for n in layer:
                n.x += shift
        for li, layer in enumerate(layers):
            global_layers[li].extend(layer)
        max_layer = max(max_layer, len(layers) - 1)
        all_nodes.update(lnodes)
        for idx, ch in cchains.items():
            chains[idx] = ch
            rev_flags[idx] = crev[idx]
        offset += (maxx - minx) + comp_gap

    if singles:
        singles.sort(key=lambda v: str(hint.get(v, v)))
        total_w = sum(widths[v] + gap for v in singles)
        # Aim for a block roughly as wide as it is tall (in layer units ~ 4 widths).
        target_w = max(max(widths[v] for v in singles), math.sqrt(total_w * 40.0)) if big else max(total_w / max(1, round(math.sqrt(len(singles) / 3))), 1)
        row = 0
        x = offset
        row_start = offset
        for v in singles:
            w = widths[v]
            if x > row_start and (x - row_start) + w > target_w:
                row += 1
                x = row_start
            n = LNode(v, w, layer=row, x=x + w / 2)
            all_nodes[v] = n
            global_layers[row].append(n)
            x += w + gap
        max_layer = max(max_layer, row)

    layers = [sorted(global_layers[li], key=lambda n: n.x) for li in range(max_layer + 1)]
    for layer in layers:
        for i, n in enumerate(layer):
            n.order = i
    width = max((n.x + n.w / 2 for layer in layers for n in layer), default=0.0)
    return LayoutResult(layers, all_nodes, chains, rev_flags, width, max_layer + 1)


def _layout_component(comp, widths, edges, edge_idx, gap, dummy_gap, dummy_w, iterations, hint, weak):
    comp_set = set(comp)
    # --- 1. cycle breaking -----------------------------------------------------
    out_e = defaultdict(list)
    in_e = defaultdict(list)
    real = []
    weak_idx = []
    for idx in edge_idx:
        s, t = edges[idx]
        if s == t or s not in comp_set or t not in comp_set:
            continue
        if idx in weak:
            weak_idx.append(idx)
            continue
        real.append(idx)
        out_e[s].append(idx)
        in_e[t].append(idx)
    order = _eades(comp, edges, real, out_e, in_e, hint)
    pos = {v: i for i, v in enumerate(order)}
    dag_edges = []  # (top, bottom, idx, reversed)
    dag_succ = defaultdict(set)
    for idx in real:
        s, t = edges[idx]
        if pos[s] < pos[t]:
            dag_edges.append((s, t, idx, False))
            dag_succ[s].add(t)
        else:
            dag_edges.append((t, s, idx, True))
            dag_succ[t].add(s)

    def reaches(a, b):
        if a == b:
            return True
        seen = {a}
        stack = [a]
        while stack:
            x = stack.pop()
            for y in dag_succ[x]:
                if y == b:
                    return True
                if y not in seen:
                    seen.add(y)
                    stack.append(y)
        return False

    # Weak edges follow whatever orientation keeps the graph acyclic.
    for idx in weak_idx:
        s, t = edges[idx]
        if reaches(t, s):
            dag_edges.append((t, s, idx, True))
            dag_succ[t].add(s)
        else:
            dag_edges.append((s, t, idx, False))
            dag_succ[s].add(t)

    # --- 2. layering -------------------------------------------------------------
    succ = defaultdict(set)
    pred = defaultdict(set)
    for a, b, _i, _r in dag_edges:
        succ[a].add(b)
        pred[b].add(a)
    indeg = {v: len(pred[v]) for v in comp}
    dq = deque(sorted((v for v in comp if indeg[v] == 0), key=lambda v: str(hint.get(v, v))))
    topo = []
    while dq:
        v = dq.popleft()
        topo.append(v)
        for w in sorted(succ[v], key=lambda v: str(hint.get(v, v))):
            indeg[w] -= 1
            if indeg[w] == 0:
                dq.append(w)
    if len(topo) < len(comp):  # should not happen; be safe
        topo.extend(v for v in comp if v not in set(topo))
    layer = {}
    for v in topo:
        layer[v] = max((layer[u] + 1 for u in pred[v] if u in layer), default=0)
    for v in reversed(topo):
        if succ[v]:
            cand = min(layer[w] for w in succ[v]) - 1
            if cand > layer[v]:
                layer[v] = cand
    nlayers = max(layer.values()) + 1

    # --- 3. nodes and dummies ------------------------------------------------------
    lnodes = {v: LNode(v, widths[v], layer=layer[v]) for v in comp}
    layers = [[] for _ in range(nlayers)]
    chains = {}
    crev = {}

    def link(a, b, w):
        a.down.append((b, w))
        b.up.append((a, w))

    for a, b, idx, rv in dag_edges:
        la, lb = layer[a], layer[b]
        chain = [lnodes[a]]
        prev = lnodes[a]
        for L in range(la + 1, lb):
            d = LNode(None, dummy_w, layer=L, dummy=True, edge=idx)
            chain.append(d)
            link(prev, d, 2.0 if not prev.dummy else 8.0)
            prev = d
        link(prev, lnodes[b], 2.0 if prev.dummy else 1.0)
        chain.append(lnodes[b])
        chains[idx] = chain
        crev[idx] = rv
    seen_dummy = set()
    for v in topo:
        layers[layer[v]].append(lnodes[v])
    for ch in chains.values():
        for d in ch[1:-1]:
            if id(d) not in seen_dummy:
                seen_dummy.add(id(d))
                layers[d.layer].append(d)

    # --- 4. ordering -----------------------------------------------------------------
    # Initial order: layer 0 by hint, then each layer by the barycenter of parents.
    layers[0].sort(key=lambda n: str(hint.get(n.id, n.id)))
    _renumber(layers[0])
    for L in range(1, nlayers):
        layers[L].sort(key=lambda n: (_bary(n.up) if n.up else 1e9, str(hint.get(n.id, "")) if n.id else ""))
        _renumber(layers[L])
    best = [list(l) for l in layers]
    best_c = _total_crossings(layers)
    if best_c > 0:
        for it in range(iterations):
            if it % 2 == 0:
                for L in range(1, nlayers):
                    _sort_layer(layers[L], "up")
            else:
                for L in range(nlayers - 2, -1, -1):
                    _sort_layer(layers[L], "down")
            _transpose(layers)
            c = _total_crossings(layers)
            if c < best_c:
                best_c = c
                best = [list(l) for l in layers]
                if c == 0:
                    break
        layers = best
        for l in layers:
            _renumber(l)

    # --- 5. coordinates ------------------------------------------------------------
    def sep(a, b):
        g = dummy_gap if (a.dummy or b.dummy) else gap
        return a.w / 2 + b.w / 2 + g

    widest = 0.0
    for l in layers:
        x = 0.0
        for i, n in enumerate(l):
            if i:
                x += sep(l[i - 1], n)
            n.x = x
        widest = max(widest, x)
    for l in layers:
        if l:
            shift = (widest - l[-1].x) / 2
            for n in l:
                n.x += shift

    def place(l, direction):
        if not l:
            return
        desired = []
        weights = []
        for n in l:
            nb = n.up if direction == "up" else n.down if direction == "down" else n.up + n.down
            if nb:
                sw = sum(w for _, w in nb)
                desired.append(sum(m.x * w for m, w in nb) / sw)
                weights.append(sw)
            else:
                desired.append(n.x)
                weights.append(0.15)
        gaps = [sep(l[i], l[i + 1]) for i in range(len(l) - 1)]
        xs = _pav_place(desired, weights, gaps)
        for n, x in zip(l, xs):
            n.x = x

    for _ in range(10):
        for L in range(1, nlayers):
            place(layers[L], "up")
        for L in range(nlayers - 2, -1, -1):
            place(layers[L], "down")
    for _ in range(2):
        for L in range(nlayers):
            place(layers[L], "both")
    return lnodes, layers, chains, crev


def _renumber(l):
    for i, n in enumerate(l):
        n.order = i


def _bary(nb):
    sw = sum(w for _, w in nb)
    return sum(m.order * w for m, w in nb) / sw


def _sort_layer(l, side):
    keyed = []
    for n in l:
        nb = n.up if side == "up" else n.down
        if nb:
            k = _bary(nb)
        else:
            k = n.order
        keyed.append((k, n.order, n))
    keyed.sort(key=lambda x: (x[0], x[1]))
    l[:] = [x[2] for x in keyed]
    _renumber(l)


def _crossings_between(upper):
    pairs = []
    for n in upper:
        for m, _w in n.down:
            pairs.append((n.order, m.order))
    if len(pairs) < 2:
        return 0
    pairs.sort()
    # Count inversions in the second coordinate with a Fenwick tree.
    size = max(p[1] for p in pairs) + 2
    tree = [0] * (size + 1)
    inv = 0
    seen = 0
    for _a, b in pairs:
        i = b + 1
        s = 0
        while i > 0:
            s += tree[i]
            i -= i & -i
        inv += seen - s
        i = b + 1
        while i <= size:
            tree[i] += 1
            i += i & -i
        seen += 1
    return inv


def _total_crossings(layers):
    return sum(_crossings_between(layers[L]) for L in range(len(layers) - 1))


def _pair_cross(a, b):
    """Crossings among edges of a and b when a is left of b."""
    c = 0
    for ma, _ in a.up:
        for mb, _ in b.up:
            if ma.order > mb.order:
                c += 1
    for ma, _ in a.down:
        for mb, _ in b.down:
            if ma.order > mb.order:
                c += 1
    return c


def _transpose(layers):
    improved = True
    passes = 0
    while improved and passes < 4:
        improved = False
        passes += 1
        for l in layers:
            if len(l) < 2 or len(l) > 160:
                continue
            for i in range(len(l) - 1):
                a, b = l[i], l[i + 1]
                if _pair_cross(a, b) > _pair_cross(b, a):
                    l[i], l[i + 1] = b, a
                    a.order, b.order = i + 1, i
                    improved = True


def _pav_place(desired, weights, gaps):
    """Minimise sum w_i (x_i - d_i)^2 subject to x_{i+1} - x_i >= g_i."""
    n = len(desired)
    offs = [0.0] * n
    for i in range(1, n):
        offs[i] = offs[i - 1] + gaps[i - 1]
    ys = [desired[i] - offs[i] for i in range(n)]
    blocks = []  # [sum_w, sum_wy, count]
    for i in range(n):
        w = weights[i]
        blocks.append([w, w * ys[i], 1])
        while len(blocks) > 1 and blocks[-2][1] / blocks[-2][0] > blocks[-1][1] / blocks[-1][0]:
            b = blocks.pop()
            blocks[-1][0] += b[0]
            blocks[-1][1] += b[1]
            blocks[-1][2] += b[2]
    out = []
    i = 0
    for sw, swy, cnt in blocks:
        v = swy / sw
        for _ in range(cnt):
            out.append(v + offs[i])
            i += 1
    return out


def _eades(nodes, edges, real, out_e, in_e, hint):
    """Eades-Lin-Smyth greedy ordering; edges pointing backwards get reversed."""
    alive = set(nodes)
    outdeg = {v: 0 for v in nodes}
    indeg = {v: 0 for v in nodes}
    for idx in real:
        s, t = edges[idx]
        outdeg[s] += 1
        indeg[t] += 1
    s1, s2 = [], []

    def remove(v):
        alive.discard(v)
        for idx in out_e[v]:
            t = edges[idx][1]
            if t in alive:
                indeg[t] -= 1
        for idx in in_e[v]:
            s = edges[idx][0]
            if s in alive:
                outdeg[s] -= 1

    key = lambda v: str(hint.get(v, v))
    while alive:
        progress = True
        while progress:
            progress = False
            sinks = sorted((v for v in alive if outdeg[v] == 0), key=key)
            for v in sinks:
                if v in alive:
                    remove(v)
                    s2.append(v)
                    progress = True
            sources = sorted((v for v in alive if indeg[v] == 0), key=key)
            for v in sources:
                if v in alive:
                    remove(v)
                    s1.append(v)
                    progress = True
        if alive:
            v = max(sorted(alive, key=key), key=lambda v: outdeg[v] - indeg[v])
            remove(v)
            s1.append(v)
    return s1 + s2[::-1]
