"""Views over the model: filtering, focus, search, descriptions and layout.

Everything both front ends need to agree on lives here: which connection
kinds exist, how they look, how they read as sentences, and how a filtered
view is laid out.
"""

from __future__ import annotations

import os
from collections import defaultdict, deque

from .layout import layout
from .project import Edge, Model, Node

VIEWS = ("modules", "files", "types")
VIEW_TITLES = {"modules": "Modules", "files": "Files", "types": "Types"}

# Every connection kind. 'layout': forward = source above target, reverse =
# target above source (UML style for inheritance). 'weak' edges never decide
# which node of a cycle goes on top.
EDGE_KINDS = {
    "include": {
        "name": "Include", "verb": "includes", "inverse": "Included by", "forward": "Includes",
        "desc": "#include of another project file",
        "color": "#6ea8fe", "dash": "", "width": 1.6, "head": "arrow", "tail": "",
        "tui": "light", "layout": "forward",
    },
    "implements": {
        "name": "Implements", "verb": "implements", "inverse": "Implemented in", "forward": "Implements",
        "desc": "a .cpp defines the methods declared in a header",
        "color": "#3dd6c6", "dash": "7 4", "width": 1.6, "head": "triangle-open", "tail": "",
        "tui": "dashed", "layout": "forward",
    },
    "forward": {
        "name": "Forward declaration", "verb": "forward-declares a type from", "inverse": "Forward-declared in",
        "forward": "Forward-declares types from",
        "desc": "class X; instead of an #include",
        "color": "#f2b45a", "dash": "3 4", "width": 1.6, "head": "chevron", "tail": "",
        "tui": "dotted", "layout": "forward", "weak": True,
    },
    "include-lib": {
        "name": "Library include", "verb": "includes", "inverse": "Included by", "forward": "Uses libraries",
        "desc": "#include of std or a third-party library",
        "color": "#8b949e", "dash": "1.5 4", "width": 1.3, "head": "arrow-small", "tail": "",
        "tui": "dotted", "layout": "forward",
    },
    "links": {
        "name": "Links only", "verb": "links", "inverse": "Linked by", "forward": "Links (no includes)",
        "desc": "in target_link_libraries, but no header of it is included",
        "color": "#ff8f5a", "dash": "", "width": 1.6, "head": "arrow", "tail": "bar",
        "tui": "double", "layout": "forward", "double": True,
    },
    "inherits": {
        "name": "Inherits", "verb": "inherits from", "inverse": "Derived classes", "forward": "Inherits from",
        "desc": "class Derived : public Base",
        "color": "#7ee787", "dash": "", "width": 2.2, "head": "triangle-open", "tail": "",
        "tui": "heavy", "layout": "reverse",
    },
    "owns": {
        "name": "Owns", "verb": "owns", "inverse": "Owned by", "forward": "Owns",
        "desc": "member by value, unique_ptr, optional or container",
        "color": "#c297ff", "dash": "", "width": 1.8, "head": "arrow-small", "tail": "diamond",
        "tui": "light", "layout": "forward",
    },
    "refers": {
        "name": "Points to", "verb": "holds a pointer/reference to", "inverse": "Referenced by",
        "forward": "Holds pointers or references to",
        "desc": "member pointer, reference, shared_ptr or weak_ptr",
        "color": "#58c4f6", "dash": "", "width": 1.4, "head": "arrow-small", "tail": "diamond-open",
        "tui": "light", "layout": "forward",
    },
    "uses": {
        "name": "Uses", "verb": "uses", "inverse": "Used by", "forward": "Uses",
        "desc": "named in a method signature or body",
        "color": "#9aa4b2", "dash": "2 4", "width": 1.3, "head": "arrow-small", "tail": "",
        "tui": "dotted", "layout": "forward", "weak": True,
    },
    "friend": {
        "name": "Friend", "verb": "grants friendship to", "inverse": "Friend of", "forward": "Befriends",
        "desc": "friend class X;",
        "color": "#ff7eb6", "dash": "8 3 2 3", "width": 1.5, "head": "arrow", "tail": "",
        "tui": "dashed", "layout": "forward", "weak": True,
    },
    "nested": {
        "name": "Nested type", "verb": "contains the nested type", "inverse": "Nested inside", "forward": "Nested types",
        "desc": "a type declared inside another",
        "color": "#e3d26f", "dash": "1 3", "width": 1.4, "head": "", "tail": "circle-plus",
        "tui": "dotted", "layout": "forward",
    },
}

VIEW_KINDS = {
    "modules": ["include", "include-lib", "links"],
    "files": ["include", "implements", "forward", "include-lib"],
    "types": ["inherits", "owns", "refers", "uses", "friend", "nested"],
}
# Kinds hidden until switched on: plain usage drowns out structure in a class diagram.
DEFAULT_OFF = {"modules": set(), "files": set(), "types": {"uses"}}

NODE_KINDS = {
    "header": {"name": "Header", "badge": "h", "shape": "pill"},
    "source": {"name": "Source", "badge": "cpp", "shape": "pill"},
    "lib": {"name": "Library", "badge": "lib", "shape": "hex"},
    "missing": {"name": "Missing file", "badge": "?", "shape": "pill"},
    "module": {"name": "Module", "badge": "mod", "shape": "box"},
    "class": {"name": "Class", "badge": "C", "shape": "pill"},
    "struct": {"name": "Struct", "badge": "S", "shape": "pill"},
    "union": {"name": "Union", "badge": "U", "shape": "pill"},
    "enum": {"name": "Enum", "badge": "E", "shape": "pill"},
    "interface": {"name": "Interface", "badge": "I", "shape": "pill"},
    "external": {"name": "External type", "badge": "ext", "shape": "hex"},
}

PALETTE = [
    "#6ea8fe", "#7ee787", "#f2b45a", "#ff7eb6", "#c297ff", "#3dd6c6",
    "#ff8f5a", "#e3d26f", "#79c0ff", "#ffa198", "#56d364", "#d2a8ff",
    "#a5d6ff", "#ffdf5d", "#f778ba", "#8ddb8c",
]
SPECIAL_GROUPS = {"(libraries)": "#8b949e", "(external)": "#8b949e", "(missing)": "#f85149"}


def group_colors(model: Model) -> dict:
    groups = sorted({n.group for n in model.nodes.values()} - set(SPECIAL_GROUPS))
    out = {g: PALETTE[i % len(PALETTE)] for i, g in enumerate(groups)}
    out.update(SPECIAL_GROUPS)
    return out


# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------


def view_graph(model: Model, view: str, kinds=None, show_libs=True, show_enums=True,
               show_isolated=True, focus=None, depth=1, direction="both", hidden_groups=()):
    """Return (nodes, edges) for a view after filters and focus."""
    if view not in VIEWS:
        view = "files"
    allowed = set((set(VIEW_KINDS[view]) - DEFAULT_OFF[view]) if kinds is None else kinds) & set(VIEW_KINDS[view])
    ids = list(model.view_nodes[view])
    nodes = {i: model.nodes[i] for i in ids if i in model.nodes}
    if not show_libs:
        nodes = {i: n for i, n in nodes.items() if n.kind not in ("lib", "external")}
    if not show_enums:
        nodes = {i: n for i, n in nodes.items() if n.kind != "enum"}
    if hidden_groups:
        hg = set(hidden_groups)
        nodes = {i: n for i, n in nodes.items() if n.group not in hg}
    edges = [e for e in model.edges[view] if e.kind in allowed and e.source in nodes and e.target in nodes]

    if focus and focus in nodes:
        keep = {focus}
        out_adj = defaultdict(list)
        in_adj = defaultdict(list)
        for e in edges:
            out_adj[e.source].append(e.target)
            in_adj[e.target].append(e.source)
        for adj, ok in ((out_adj, direction in ("both", "out")), (in_adj, direction in ("both", "in"))):
            if not ok:
                continue
            frontier = {focus}
            for _ in range(max(1, depth)):
                nxt = set()
                for v in frontier:
                    nxt.update(adj.get(v, ()))
                nxt -= keep
                keep |= nxt
                frontier = nxt
                if not frontier:
                    break
        nodes = {i: n for i, n in nodes.items() if i in keep}
        edges = [e for e in edges if e.source in keep and e.target in keep]
    elif not show_isolated:
        linked = {e.source for e in edges} | {e.target for e in edges}
        nodes = {i: n for i, n in nodes.items() if i in linked}
    else:
        # Libraries without any visible edge are noise.
        linked = {e.source for e in edges} | {e.target for e in edges}
        nodes = {i: n for i, n in nodes.items() if i in linked or n.kind not in ("lib", "external", "missing")}
    return list(nodes.values()), edges


def kind_counts(model: Model, view: str) -> dict:
    out = {k: 0 for k in VIEW_KINDS[view]}
    for e in model.edges[view]:
        if e.kind in out:
            out[e.kind] += 1
    return out


def layout_edges(edges):
    """Edges in layout direction plus the set of weak edge indices."""
    pairs = []
    weak = set()
    for idx, e in enumerate(edges):
        meta = EDGE_KINDS[e.kind]
        if meta["layout"] == "reverse":
            pairs.append((e.target, e.source))
        else:
            pairs.append((e.source, e.target))
        if meta.get("weak"):
            weak.add(idx)
    return pairs, weak


def order_hint(nodes):
    rank = {"module": 0, "source": 1, "header": 2, "class": 1, "interface": 1, "struct": 2, "enum": 3, "lib": 8, "external": 8, "missing": 9}
    return {n.id: f"{rank.get(n.kind, 5)}|{n.group}|{n.label.lower()}" for n in nodes}


# ---------------------------------------------------------------------------
# Web layout (pixels)
# ---------------------------------------------------------------------------

NODE_H = 34
LAYER_GAP = 104
CHAR_W = 7.3


def badge_for(n: Node) -> str:
    b = NODE_KINDS.get(n.kind, {}).get("badge", "")
    if n.kind == "module" and "executable" in n.flags:
        b = "exe"
    if "template" in n.flags:
        b += "<>"
    return b


def node_width_px(n: Node) -> float:
    b = badge_for(n)
    return round(len(n.label) * CHAR_W + (len(b) * 6.2 + 10 if b else 0) + 45, 1)


def web_layout(model: Model, view: str, **opts) -> dict:
    nodes, edges = view_graph(model, view, **opts)
    widths = {n.id: node_width_px(n) for n in nodes}
    pairs, weak = layout_edges(edges)
    res = layout([n.id for n in nodes], widths, pairs, gap=30, dummy_gap=16, dummy_w=10, comp_gap=90,
                 order_hint=order_hint(nodes), weak=weak)
    top = 40.0

    def ly(L):
        return top + L * LAYER_GAP

    # Ports: spread edges along the top/bottom of each node.
    ports_down = defaultdict(list)  # node id -> [(edge idx, other x)]
    ports_up = defaultdict(list)
    for idx, ch in enumerate(res.chains):
        if not ch:
            continue
        a, b = ch[0], ch[-1]
        ports_down[a.id].append((idx, ch[1].x))
        ports_up[b.id].append((idx, ch[-2].x))
    off_down = {}
    off_up = {}
    for table, store in ((ports_down, off_down), (ports_up, off_up)):
        for nid, lst in table.items():
            lst.sort(key=lambda t: t[1])
            k = len(lst)
            w = widths[nid]
            span = min(w * 0.72, max(0, (k - 1)) * 13.0)
            for i, (idx, _x) in enumerate(lst):
                store[(nid, idx)] = (-span / 2 + span * i / (k - 1)) if k > 1 else 0.0

    colors = group_colors(model)
    out_nodes = []
    for n in nodes:
        ln = res.nodes[n.id]
        out_nodes.append({
            "id": n.id, "label": n.label, "sub": n.sub, "kind": n.kind, "group": n.group,
            "x": round(ln.x, 1), "y": round(ly(ln.layer), 1), "w": widths[n.id], "h": NODE_H,
            "flags": sorted(n.flags), "metrics": n.metrics, "changed": n.id in model.changed,
            "path": n.path, "line": n.line, "badge": badge_for(n),
        })
    out_edges = []
    for idx, e in enumerate(edges):
        ch = res.chains[idx]
        if not ch:
            continue
        a, b = ch[0], ch[-1]
        pts = [(a.x + off_down.get((a.id, idx), 0.0), ly(a.layer) + NODE_H / 2)]
        for d in ch[1:-1]:
            pts.append((d.x, ly(d.layer)))
        pts.append((b.x + off_up.get((b.id, idx), 0.0), ly(b.layer) - NODE_H / 2))
        logical_up = res.reversed[idx] != (EDGE_KINDS[e.kind]["layout"] == "reverse")
        if logical_up:
            pts.reverse()
        out_edges.append({
            "id": f"{e.source}|{e.kind}|{e.target}", "s": e.source, "t": e.target, "kind": e.kind,
            "label": e.label, "weight": e.weight, "flags": sorted(e.flags),
            "points": [[round(x, 1), round(y, 1)] for x, y in pts],
            "sentence": sentence(model, e),
        })
    height = ly(max(res.layer_count - 1, 0)) + NODE_H / 2 + 40
    group_counts: dict = defaultdict(int)
    for nid in model.view_nodes[view]:
        gn = model.nodes[nid]
        if gn.kind in ("lib", "external") and not opts.get("show_libs", True):
            continue
        group_counts[gn.group] += 1
    return {
        "version": model.version, "view": view, "nodes": out_nodes, "edges": out_edges,
        "bounds": [0, 0, round(res.width, 1), round(height, 1)],
        "groups": {g: c for g, c in colors.items() if any(n["group"] == g for n in out_nodes)},
        "counts": kind_counts(model, view),
        "group_counts": dict(group_counts),
        "total_nodes": len(model.view_nodes[view]),
    }


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


def sentence(model: Model, e: Edge) -> str:
    s = model.nodes[e.source].label
    t = model.nodes[e.target].label
    meta = EDGE_KINDS[e.kind]
    if e.kind == "inherits":
        return f"{s} inherits from {t}" + (f" ({e.label})" if e.label else "")
    if e.kind in ("owns", "refers") and e.label:
        return f"{s} {meta['verb']} {t} (member {e.label})"
    if e.kind == "forward":
        return f"{s} forward-declares {e.label} from {t}"
    if e.kind == "implements":
        return f"{s} implements {t}" + (f" ({e.label})" if e.label else "")
    if e.kind in ("include", "include-lib") and model.nodes[e.source].kind == "module":
        linked = " and links it in CMake" if "linked" in e.flags else " but does not link it in CMake" if "unlinked" in e.flags else ""
        return f"{s} includes {t} headers {e.weight}×{linked}"
    if e.kind == "links":
        return f"{s} links {t} ({e.label})"
    return f"{s} {meta['verb']} {t}"


def describe(model: Model, node_id: str, view: str | None = None) -> dict | None:
    n = model.nodes.get(node_id)
    if n is None:
        return None
    if view is None:
        view = "files" if node_id[:2] in ("f:", "l:", "?:") else "types" if node_id[:2] in ("t:", "x:") else "modules"
    colors = group_colors(model)
    sections = []
    out_by = defaultdict(list)
    in_by = defaultdict(list)
    for e in model.edges[view]:
        if e.source == node_id:
            out_by[e.kind].append(e)
        if e.target == node_id:
            in_by[e.kind].append(e)

    def item(other_id, e):
        o = model.nodes[other_id]
        ref = e.refs[0] if e.refs else None
        note = e.label if e.kind not in ("include", "include-lib") else ""
        if e.kind in ("include", "include-lib") and o.kind == "module":
            note = ""
        if model.nodes[e.source].kind == "module" and e.kind != "links":
            note = f"{e.weight}×"
        return {
            "id": other_id, "label": o.label, "kind": o.kind, "group": o.group,
            "color": colors.get(o.group, "#8b949e"), "note": note, "edge": e.kind,
            "path": ref[0] if ref else None, "line": ref[1] if ref else None,
            "code": ref[2] if ref and len(ref) > 2 else "", "flags": sorted(e.flags),
            "sentence": sentence(model, e),
        }

    for kind in VIEW_KINDS[view]:
        meta = EDGE_KINDS[kind]
        if out_by.get(kind):
            items = sorted((item(e.target, e) for e in out_by[kind]), key=lambda x: x["label"].lower())
            sections.append({"title": meta["forward"], "kind": kind, "dir": "out", "items": items})
        if in_by.get(kind):
            items = sorted((item(e.source, e) for e in in_by[kind]), key=lambda x: x["label"].lower())
            sections.append({"title": meta["inverse"], "kind": kind, "dir": "in", "items": items})

    links = []
    if node_id.startswith("f:"):
        for t in model.file_types.get(node_id, ()):
            tn = model.nodes[t]
            links.append({"id": t, "label": tn.label, "kind": tn.kind, "view": "types", "line": tn.line,
                          "color": colors.get(tn.group, "#8b949e")})
        if links:
            sections.insert(0, {"title": "Defines", "kind": "defines", "dir": "out", "items": [
                {**l, "note": NODE_KINDS[l["kind"]]["name"].lower(), "edge": "", "path": n.path, "code": "", "flags": [], "sentence": ""} for l in links]})
    if node_id.startswith("t:"):
        f = model.type_file.get(node_id)
        if f:
            fn = model.nodes[f]
            sections.insert(0, {"title": "Defined in", "kind": "defined", "dir": "in", "items": [
                {"id": f, "label": fn.label, "kind": fn.kind, "view": "files", "group": fn.group,
                 "color": colors.get(fn.group, "#8b949e"), "note": f"line {n.line}", "edge": "",
                 "path": fn.path, "line": n.line, "code": "", "flags": [], "sentence": ""}]})
    if node_id.startswith("m:"):
        files = [m for m in model.view_nodes["files"] if m.startswith("f:") and model.nodes[m].group == n.label]
        if files:
            sections.append({"title": "Files", "kind": "files", "dir": "out", "items": [
                {"id": f, "label": model.nodes[f].label, "kind": model.nodes[f].kind, "view": "files",
                 "group": n.group, "color": colors.get(n.group), "note": model.nodes[f].sub, "edge": "",
                 "path": model.nodes[f].path, "line": 1, "code": "", "flags": [], "sentence": ""}
                for f in sorted(files, key=lambda f: model.nodes[f].label.lower())]})

    insights = [
        {"severity": i.severity, "kind": i.kind, "title": i.title, "detail": i.detail, "refs": i.refs}
        for i in model.insights if node_id in i.nodes
    ]
    m = n.metrics
    facts = []
    if n.kind in ("header", "source"):
        facts.append(("Lines", m.get("lines", 0)))
        facts.append(("Includes", m.get("includes", 0)))
        facts.append(("Included by", m.get("included_by", 0)))
        if "pulls_in" in m:
            facts.append(("Pulls in", f"{m['pulls_in']} headers"))
        tus = model.stats.get("translation_units", 0)
        if n.kind == "header" and tus:
            facts.append(("Rebuilds", f"{m.get('impact', 0)} / {tus} .cpp files"))
    elif n.kind == "module":
        facts += [("Files", m.get("files", 0)), ("Lines", m.get("lines", 0)), ("Types", m.get("classes", 0))]
    elif n.kind in ("class", "struct", "union", "interface"):
        facts += [("Fields", m.get("fields", 0)), ("Methods", m.get("methods", 0))]
    elif n.kind == "lib":
        if "users" in m:
            facts.append(("Included from", f"{m['users']} files"))
    return {
        "id": n.id, "label": n.label, "kind": n.kind, "kind_name": NODE_KINDS.get(n.kind, {}).get("name", n.kind),
        "group": n.group, "color": colors.get(n.group, "#8b949e"), "sub": n.sub, "path": n.path, "line": n.line,
        "flags": sorted(n.flags), "facts": facts, "sections": sections, "insights": insights, "view": view,
        "impact_ratio": (m.get("impact", 0) / tus) if (n.kind == "header" and (tus := model.stats.get("translation_units", 0))) else None,
    }


def search(model: Model, query: str, limit: int = 30) -> list:
    q = query.strip().lower()
    if not q:
        return []
    out = []
    for view in VIEWS:
        for nid in model.view_nodes[view]:
            n = model.nodes[nid]
            if view != "files" and nid.startswith("l:"):
                continue
            label = n.label.lower()
            hay = f"{label} {(n.path or '').lower()}"
            score = None
            if label == q:
                score = 0
            elif label.startswith(q):
                score = 1
            elif q in label:
                score = 2 + label.index(q) / 100
            elif q in hay:
                score = 4
            else:
                # Subsequence match: 'vkr' -> vk_renderer
                j = 0
                for ch in label:
                    if j < len(q) and ch == q[j]:
                        j += 1
                if j == len(q):
                    score = 6
            if score is not None:
                out.append((score, len(label), view, n))
    out.sort(key=lambda t: (t[0], t[1], VIEWS.index(t[2])))
    seen = set()
    res = []
    for score, _l, view, n in out:
        if n.id in seen:
            continue
        seen.add(n.id)
        res.append({"id": n.id, "label": n.label, "kind": n.kind, "view": view, "sub": n.sub, "group": n.group})
        if len(res) >= limit:
            break
    return res


def insights_json(model: Model) -> list:
    return [
        {"kind": i.kind, "severity": i.severity, "title": i.title, "detail": i.detail,
         "nodes": i.nodes, "view": i.view, "refs": i.refs}
        for i in model.insights
    ]


def meta_json() -> dict:
    return {"views": list(VIEWS), "view_titles": VIEW_TITLES, "edge_kinds": EDGE_KINDS,
            "view_kinds": VIEW_KINDS, "node_kinds": NODE_KINDS,
            "default_off": {v: sorted(k) for v, k in DEFAULT_OFF.items()}}


def summary_json(model: Model) -> dict:
    tus = model.stats.get("translation_units", 0)
    heavy = sorted(
        (n for n in model.nodes.values() if n.kind == "header" and n.metrics.get("impact")),
        key=lambda n: -n.metrics["impact"],
    )[:8]
    colors = group_colors(model)
    return {
        "name": model.name, "root": model.root, "version": model.version, "stats": model.stats,
        "compile_db": model.has_compile_db, "build_dir": model.build_dir,
        "heavy": [{"id": n.id, "label": n.label, "impact": n.metrics["impact"], "of": tus,
                   "color": colors.get(n.group)} for n in heavy],
        "groups": colors,
    }


def read_snippet(model: Model, path: str, line: int, context: int = 4) -> dict | None:
    root = os.path.realpath(model.root)
    full = os.path.realpath(os.path.join(root, path))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    line = max(1, min(line or 1, len(lines) or 1))
    lo = max(1, line - context)
    hi = min(len(lines), line + context)
    return {"path": path, "line": line, "start": lo, "lines": lines[lo - 1 : hi]}
