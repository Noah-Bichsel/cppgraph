"""Character-cell rendering of a laid-out graph.

Nodes become boxes, edges are routed through horizontal channels between
layers. Each channel gets as many tracks as needed; tracks are ordered with a
vertical-constraint graph so lines only cross where the graph itself forces
it. Line junctions are merged into proper box-drawing characters, and every
connection kind has its own line style, colour and end glyphs.
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict

from .graph import EDGE_KINDS, group_colors, layout_edges, order_hint, view_graph
from .layout import layout

N, E, S, W = 1, 2, 4, 8

GLYPHS = {
    "light": {N | S: "│", E | W: "─", S | E: "╭", S | W: "╮", N | E: "╰", N | W: "╯", N | S | E: "├",
              N | S | W: "┤", E | W | S: "┬", E | W | N: "┴", 15: "┼", N: "│", S: "│", E: "─", W: "─"},
    "heavy": {N | S: "┃", E | W: "━", S | E: "┏", S | W: "┓", N | E: "┗", N | W: "┛", N | S | E: "┣",
              N | S | W: "┫", E | W | S: "┳", E | W | N: "┻", 15: "╋", N: "┃", S: "┃", E: "━", W: "━"},
    "double": {N | S: "║", E | W: "═", S | E: "╔", S | W: "╗", N | E: "╚", N | W: "╝", N | S | E: "╠",
               N | S | W: "╣", E | W | S: "╦", E | W | N: "╩", 15: "╬", N: "║", S: "║", E: "═", W: "═"},
}
GLYPHS["dashed"] = {**GLYPHS["light"], N | S: "┆", E | W: "┄", N: "┆", S: "┆", E: "┄", W: "┄"}
GLYPHS["dotted"] = {**GLYPHS["light"], N | S: "┊", E | W: "┈", N: "┊", S: "┊", E: "┈", W: "┈"}

ASCII = {N | S: "|", E | W: "-", S | E: "+", S | W: "+", N | E: "+", N | W: "+", N | S | E: "+", N | S | W: "+",
         E | W | S: "+", E | W | N: "+", 15: "+", N: "|", S: "|", E: "-", W: "-"}
ASCII_DASH = {**ASCII, N | S: ":", E | W: "."}

# End glyphs: (pointing down / at the lower end, pointing up / at the upper end)
END_GLYPHS = {
    "arrow": ("▼", "▲"), "arrow-small": ("▾", "▴"), "triangle-open": ("▽", "△"), "chevron": ("∨", "∧"),
    "diamond": ("◆", "◆"), "diamond-open": ("◇", "◇"), "circle-plus": ("⊕", "⊕"), "bar": ("╩", "╦"),
}
END_ASCII = {"arrow": ("v", "^"), "arrow-small": ("v", "^"), "triangle-open": ("V", "A"), "chevron": ("v", "^"),
             "diamond": ("*", "*"), "diamond-open": ("o", "o"), "circle-plus": ("+", "+"), "bar": ("=", "=")}

NODE_GLYPH = {"header": "●", "source": "■", "lib": "◈", "external": "◇", "missing": "×", "module": "▣",
              "class": "●", "struct": "■", "union": "▲", "enum": "◆", "interface": "○"}
NODE_GLYPH_ASCII = {"header": "h", "source": "c", "lib": "L", "external": "x", "missing": "!", "module": "M",
                    "class": "C", "struct": "S", "union": "U", "enum": "E", "interface": "I"}

BORDERS = {
    # tl, tr, bl, br, h, v, port_bottom, port_top
    "round": ("╭", "╮", "╰", "╯", "─", "│", "┬", "┴"),
    "square": ("┌", "┐", "└", "┘", "─", "│", "┬", "┴"),
    "double": ("╔", "╗", "╚", "╝", "═", "║", "╤", "╧"),
    "dashed": ("╭", "╮", "╰", "╯", "┄", "┆", "┬", "┴"),
    "heavy": ("┏", "┓", "┗", "┛", "━", "┃", "┯", "┷"),
}
BORDER_ASCII = ("+", "+", "+", "+", "-", "|", "+", "+")
NODE_BORDER = {"header": "round", "source": "square", "module": "double", "lib": "dashed", "external": "dashed",
               "missing": "heavy", "class": "round", "struct": "square", "union": "square", "enum": "round",
               "interface": "dashed"}


def hex_rgb(h: str):
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


TEXT = (230, 237, 243)
MUTED = (139, 148, 158)
FAINT = (92, 102, 117)
DIM = (58, 65, 78)
RED = (248, 81, 73)
GREEN = (63, 185, 80)
AMBER = (242, 180, 90)


class TermGraph:
    """A view laid out on a character canvas."""

    def __init__(self, model, view, ascii_only=False, **opts):
        self.model = model
        self.view = view
        self.ascii = ascii_only
        nodes, edges = view_graph(model, view, **opts)
        self.node_list = nodes
        self.nodes = {n.id: n for n in nodes}
        self.edges = edges
        self.colors = {g: hex_rgb(c) for g, c in group_colors(model).items()}
        self.kind_rgb = {k: hex_rgb(m["color"]) for k, m in EDGE_KINDS.items()}
        self.incident = defaultdict(list)
        for i, e in enumerate(edges):
            self.incident[e.source].append(i)
            self.incident[e.target].append(i)
        self._build()

    # ------------------------------------------------------------------ layout
    def _build(self):
        nodes, edges = self.node_list, self.edges
        widths = {n.id: len(n.label) + 6 for n in nodes}
        pairs, weak = layout_edges(edges)
        res = layout([n.id for n in nodes], widths, pairs, gap=3, dummy_gap=1, dummy_w=1, comp_gap=6,
                     order_hint=order_hint(nodes), weak=weak)
        self.res = res
        margin = 2
        left = {}
        for layer in res.layers:
            prev_right = -10**9
            prev_dummy = True
            for ln in layer:
                w = int(ln.w)
                gap = 1 if (ln.dummy or prev_dummy) else 3
                l = int(round(ln.x - ln.w / 2)) + margin
                l = max(l, prev_right + gap + 1)
                left[id(ln)] = l
                prev_right = l + w - 1
                prev_dummy = ln.dummy
        self.left = left

        def center(ln):
            return left[id(ln)] + int(ln.w) // 2

        # Segments between consecutive layers.
        segs = []  # dict(edge, upper, lower, L, xs, xt, first, last)
        for idx, ch in enumerate(res.chains):
            if not ch:
                continue
            for i in range(len(ch) - 1):
                segs.append({"edge": idx, "upper": ch[i], "lower": ch[i + 1], "L": ch[i].layer,
                             "first": i == 0, "last": i == len(ch) - 2})
        # Ports.
        down = defaultdict(list)
        up = defaultdict(list)
        for s in segs:
            if s["upper"].dummy:
                s["xs"] = left[id(s["upper"])]
            else:
                down[id(s["upper"])].append(s)
            if s["lower"].dummy:
                s["xt"] = left[id(s["lower"])]
            else:
                up[id(s["lower"])].append(s)

        def spread(ln, lst, key):
            l = left[id(ln)]
            w = int(ln.w)
            lo, hi = (l + 2, l + w - 3) if w >= 7 else (l + 1, l + w - 2)
            lst.sort(key=key)
            k = len(lst)
            c = l + w // 2
            if k == 1:
                return [c]
            span = hi - lo
            if k - 1 >= span:
                return [lo + round(i * span / (k - 1)) for i in range(k)]
            # Keep ports compact around the centre, two columns apart when possible.
            step = min(2, span / (k - 1)) if span / (k - 1) < 2 else 2
            total = step * (k - 1)
            start = max(lo, min(hi - total, c - total / 2))
            return [int(round(start + i * step)) for i in range(k)]

        lnodes_by_id = {}
        for layer in res.layers:
            for ln in layer:
                lnodes_by_id[id(ln)] = ln
        for key, lst in down.items():
            ln = lnodes_by_id[key]
            for s, x in zip(sorted(lst, key=lambda s: center(s["lower"])), spread(ln, lst, lambda s: center(s["lower"]))):
                s["xs"] = x
        for key, lst in up.items():
            ln = lnodes_by_id[key]
            for s, x in zip(sorted(lst, key=lambda s: center(s["upper"])), spread(ln, lst, lambda s: center(s["upper"]))):
                s["xt"] = x

        # Track assignment per channel.
        by_layer = defaultdict(list)
        for s in segs:
            by_layer[s["L"]].append(s)
        tracks_per = {}
        for L, lst in by_layer.items():
            tracks_per[L] = _assign_tracks(lst)

        # Rows.
        ys = []
        y = 1
        for L in range(res.layer_count):
            ys.append(y)
            T = tracks_per.get(L, 0)
            y += 3 + (T + 2 if L in by_layer else 2)
        self.ys = ys
        self.segs = segs
        width = max((left[id(ln)] + int(ln.w) for layer in res.layers for ln in layer), default=10) + margin
        height = (ys[-1] + 3 + 1) if ys else 4
        self.width, self.height = width, height

        # Node boxes in canvas coordinates.
        self.boxes = {}
        for layer in res.layers:
            for ln in layer:
                if ln.dummy:
                    continue
                self.boxes[ln.id] = (left[id(ln)], ys[ln.layer], int(ln.w), 3)
        self._draw()

    # ------------------------------------------------------------------ drawing
    def _draw(self):
        Wd, Ht = self.width, self.height
        contrib = defaultdict(list)  # (x, y) -> [(edge, mask)]
        ys = self.ys

        def add(x, y, edge, mask):
            contrib[(x, y)].append((edge, mask))

        def path(points, edge):
            for (x0, y0), (x1, y1) in zip(points, points[1:]):
                if x0 == x1:
                    step = 1 if y1 > y0 else -1
                    for y in range(y0, y1, step):
                        add(x0, y, edge, S if step > 0 else N)
                        add(x0, y + step, edge, N if step > 0 else S)
                else:
                    step = 1 if x1 > x0 else -1
                    for x in range(x0, x1, step):
                        add(x, y0, edge, E if step > 0 else W)
                        add(x + step, y0, edge, W if step > 0 else E)

        ends = {}  # (x, y) -> (glyph, edge)
        ports = {}  # (x, y) -> 'bottom' | 'top'
        self.polys = []  # (edge index, [(x, y), ...]) for drawing zoomed out
        for s in self.segs:
            L = s["L"]
            up_ln, lo_ln = s["upper"], s["lower"]
            r_top = ys[L] + 2  # bottom border row (or last dummy row)
            r0 = ys[L] + 3
            r_bot = ys[L + 1]  # top border row of lower layer
            ra = r_bot - 1
            rt = r0 + 1 + s.get("track", 0)
            xs, xt = s["xs"], s["xt"]
            if xs == xt:
                pts = [(xs, r_top), (xs, r_bot)]
            else:
                pts = [(xs, r_top), (xs, rt), (xt, rt), (xt, r_bot)]
            path(pts, s["edge"])
            self.polys.append((s["edge"], pts))
            if not up_ln.dummy:
                ports[(xs, r_top)] = "bottom"
            if not lo_ln.dummy:
                ports[(xt, r_bot)] = "top"
            if lo_ln.dummy:
                path([(xt, r_bot), (xt, r_bot + 2)], s["edge"])
                self.polys.append((s["edge"], [(xt, r_bot), (xt, r_bot + 2)]))

        # End glyphs.
        for idx, e in enumerate(self.edges):
            ch = self.res.chains[idx]
            if not ch:
                continue
            meta = EDGE_KINDS[e.kind]
            first = next(s for s in self.segs if s["edge"] == idx and s["upper"] is ch[0])
            last = next(s for s in self.segs if s["edge"] == idx and s["lower"] is ch[-1])
            top_cell = (first["xs"], ys[ch[0].layer] + 3)
            bot_cell = (last["xt"], ys[ch[-1].layer] - 1)
            logical_up = self.res.reversed[idx] != (meta["layout"] == "reverse")
            head_cell, head_dir = (top_cell, 1) if logical_up else (bot_cell, 0)
            tail_cell, tail_dir = (bot_cell, 0) if logical_up else (top_cell, 1)
            table = END_ASCII if self.ascii else END_GLYPHS
            if meta["tail"] and meta["tail"] in table and meta["tail"] != "bar":
                ends[tail_cell] = (table[meta["tail"]][tail_dir], idx)
            if meta["head"] and meta["head"] in table:
                ends[head_cell] = (table[meta["head"]][head_dir], idx)

        chars = [[" "] * Wd for _ in range(Ht)]
        owner = [[None] * Wd for _ in range(Ht)]
        for (x, y), lst in contrib.items():
            if not (0 <= y < Ht and 0 <= x < Wd):
                continue
            edge_ids = {e for e, _ in lst}
            if len(edge_ids) == 1:
                mask = 0
                for _, m in lst:
                    mask |= m
                eid = lst[0][0]
            else:
                per = defaultdict(int)
                for e, m in lst:
                    per[e] |= m
                srcs = {self.edges[e].source for e in per}
                tgts = {self.edges[e].target for e in per}
                kinds = {self.edges[e].kind for e in per}
                if (len(srcs) == 1 or len(tgts) == 1) and len(kinds) == 1:
                    mask = 0
                    for m in per.values():
                        mask |= m
                    eid = min(per)
                else:
                    vert = [e for e, m in per.items() if m & (N | S) == (N | S)]
                    horiz = [e for e, m in per.items() if m & (E | W) == (E | W)]
                    if vert and horiz and set(vert) != set(horiz):
                        eid = vert[0]
                        mask = per[eid]
                    else:
                        eid = max(per, key=lambda e: bin(per[e]).count("1"))
                        mask = 0
                        for m in per.values():
                            mask |= m
            style = self._style(self.edges[eid])
            table = (ASCII_DASH if style in ("dashed", "dotted") else ASCII) if self.ascii else GLYPHS[style]
            chars[y][x] = table.get(mask, table[N | S] if mask & (N | S) else table[E | W])
            owner[y][x] = ("e", eid)
        for (x, y), (g, eid) in ends.items():
            if 0 <= y < Ht and 0 <= x < Wd:
                chars[y][x] = g
                owner[y][x] = ("e", eid)

        # Boxes on top.
        for nid, (x, y, w, h) in self.boxes.items():
            n = self.nodes[nid]
            b = BORDER_ASCII if self.ascii else BORDERS[NODE_BORDER.get(n.kind, "round")]
            tl, tr, bl, br, hz, vt, pb, pt = b
            row0 = [tl] + [hz] * (w - 2) + [tr]
            row2 = [bl] + [hz] * (w - 2) + [br]
            for i in range(w):
                if ports.get((x + i, y)) == "top" and 0 < i < w - 1:
                    row0[i] = pt
                if ports.get((x + i, y + 2)) == "bottom" and 0 < i < w - 1:
                    row2[i] = pb
            glyph = (NODE_GLYPH_ASCII if self.ascii else NODE_GLYPH).get(n.kind, "●")
            mid = [vt, " ", glyph, " "] + list(n.label) + [" ", vt]
            for i in range(w):
                chars[y][x + i] = row0[i]
                chars[y + 1][x + i] = mid[i] if i < len(mid) else " "
                chars[y + 2][x + i] = row2[i]
                owner[y][x + i] = ("b", nid)
                owner[y + 2][x + i] = ("b", nid)
                owner[y + 1][x + i] = ("b", nid) if i in (0, w - 1) else ("g", nid) if i == 2 else ("l", nid)
        self.chars = chars
        self.owner = owner

    def _style(self, e):
        if "via-fwd" in e.flags:
            return "dashed"
        return EDGE_KINDS[e.kind]["tui"]

    # ------------------------------------------------------------------ queries
    def node_at(self, x, y):
        if 0 <= y < self.height and 0 <= x < self.width:
            o = self.owner[y][x]
            if o and o[0] in ("b", "g", "l"):
                return o[1]
        return None

    def center_of(self, nid):
        x, y, w, h = self.boxes[nid]
        return x + w // 2, y + 1

    def neighbours(self, nid):
        out = set()
        for i in self.incident.get(nid, ()):
            e = self.edges[i]
            out.add(e.target if e.source == nid else e.source)
        return out

    # ------------------------------------------------------------------ colours
    def cell_style(self, x, y, active=None, near=None, flash=()):
        """-> (char, fg, bg, bold) for a canvas cell."""
        ch = self.chars[y][x]
        o = self.owner[y][x]
        if o is None:
            return ch, None, None, False
        kind = o[0]
        if kind == "e":
            e = self.edges[o[1]]
            col = self.kind_rgb[e.kind]
            if "cycle" in e.flags:
                col = RED
            elif "unused" in e.flags:
                col = tuple(int(c * 0.6) for c in col)
            if active is not None:
                if e.source == active or e.target == active:
                    return ch, col, None, True
                return ch, DIM, None, False
            return ch, col, None, False
        nid = o[1]
        n = self.nodes[nid]
        gcol = self.colors.get(n.group, MUTED)
        dim = active is not None and nid != active and nid not in (near or ())
        if kind == "b":
            col = RED if ("cycle" in n.flags or n.kind == "missing") else gcol
            if nid == active:
                return ch, col, None, True
            return ch, DIM if dim else col, None, False
        if kind == "g":
            return ch, DIM if dim else gcol, None, False
        # label
        if nid in flash:
            return ch, (10, 14, 20), GREEN, True
        if nid == active:
            return ch, (10, 14, 20), gcol, True
        if dim:
            return ch, FAINT, None, False
        return ch, (MUTED if n.kind in ("lib", "external") else TEXT), None, n.kind in ("module",)


# ---------------------------------------------------------------------- output


def supports_truecolor() -> bool:
    ct = os.environ.get("COLORTERM", "").lower()
    if ct in ("truecolor", "24bit"):
        return True
    if os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM", "").lower() in (
            "iterm.app", "wezterm", "vscode", "ghostty", "hyper", "tabby", "warpterminal"):
        return True  # Windows Terminal, iTerm2, VS Code's terminal...
    if os.name == "nt":  # a Windows 10+ console with VT on handles 24-bit colour
        return sys.getwindowsversion().build >= 14931
    term = os.environ.get("TERM", "")
    return any(t in term for t in ("kitty", "alacritty", "wezterm", "foot", "ghostty", "direct", "iterm"))


def _rgb_to_256(c):
    r, g, b = c
    if r == g == b:
        if r < 8:
            return 16
        if r > 248:
            return 231
        return 232 + round((r - 8) / 247 * 24)
    q = lambda v: 0 if v < 48 else 1 if v < 115 else (v - 35) // 40
    return 16 + 36 * q(r) + 6 * q(g) + q(b)


class Sgr:
    def __init__(self, truecolor=True, enabled=True):
        self.truecolor = truecolor
        self.enabled = enabled

    def fg(self, c):
        if c is None:
            return "39"
        return f"38;2;{c[0]};{c[1]};{c[2]}" if self.truecolor else f"38;5;{_rgb_to_256(c)}"

    def bg(self, c):
        if c is None:
            return "49"
        return f"48;2;{c[0]};{c[1]};{c[2]}" if self.truecolor else f"48;5;{_rgb_to_256(c)}"

    def style(self, fg, bg, bold):
        if not self.enabled:
            return ""
        return f"\x1b[0;{'1;' if bold else ''}{self.fg(fg)};{self.bg(bg)}m"


def legend_lines(view, sgr: Sgr, ascii_only=False):
    from .graph import VIEW_KINDS

    out = []
    for kind in VIEW_KINDS[view]:
        meta = EDGE_KINDS[kind]
        style = meta["tui"]
        table = GLYPHS[style] if not ascii_only else (ASCII_DASH if style in ("dashed", "dotted") else ASCII)
        line = table[E | W] * 6
        ends = END_ASCII if ascii_only else END_GLYPHS
        head = ends[meta["head"]][0] if meta["head"] else ""
        tail = ends[meta["tail"]][0] if meta["tail"] else ""
        sample = (tail + line + head).ljust(8)
        col = hex_rgb(meta["color"])
        out.append(f"{sgr.style(col, None, True)}{sample}{sgr.style(None, None, False)} "
                   f"{meta['name']:<20}{sgr.style(MUTED, None, False)}{meta['desc']}{sgr.style(None, None, False) if sgr.enabled else ''}"
                   + ("\x1b[0m" if sgr.enabled else ""))
    return out


def render_static(model, view, color=True, ascii_only=False, truecolor=None, **opts) -> str:
    """Render a whole view as text (for `cppgraph print`)."""
    tg = TermGraph(model, view, ascii_only=ascii_only, **opts)
    sgr = Sgr(supports_truecolor() if truecolor is None else truecolor, enabled=color)
    lines = []
    for y in range(tg.height):
        buf = []
        cur = None
        for x in range(tg.width):
            ch, fg, bg, bold = tg.cell_style(x, y)
            st = (fg, bg, bold)
            if st != cur and color:
                buf.append(sgr.style(fg, bg, bold))
                cur = st
            buf.append(ch)
        line = "".join(buf).rstrip()
        if color:
            line += "\x1b[0m"
        lines.append(line)
    while lines and not lines[-1].replace("\x1b[0m", "").strip():
        lines.pop()
    return "\n".join(lines), tg


def _assign_tracks(segs):
    """Give every non-straight segment in a channel a track. Returns track count."""
    bent = [s for s in segs if s["xs"] != s["xt"]]
    for s in segs:
        s["track"] = 0
    if not bent:
        return 0
    for s in bent:
        s["lo"] = min(s["xs"], s["xt"])
        s["hi"] = max(s["xs"], s["xt"])
    n = len(bent)
    above = defaultdict(set)  # a -> {b}: a must be above b
    indeg = [0] * n
    for i in range(n):
        a = bent[i]
        for j in range(n):
            if i == j:
                continue
            b = bent[j]
            # a's downward drop at xs crosses b's horizontal unless a is above b.
            if b["lo"] <= a["xs"] <= b["hi"] and a["xs"] != b["xs"]:
                if j not in above[i]:
                    above[i].add(j)
                    indeg[j] += 1
            # a's final drop at xt crosses b's horizontal unless b is above a.
            if b["lo"] <= a["xt"] <= b["hi"] and a["xt"] != b["xt"]:
                if i not in above[j]:
                    above[j].add(i)
                    indeg[i] += 1
    # Topological order, breaking cycles at the node with the fewest constraints.
    remaining = set(range(n))
    order = []
    while remaining:
        ready = [i for i in remaining if indeg[i] == 0]
        if not ready:
            ready = [min(remaining, key=lambda i: (indeg[i], bent[i]["lo"]))]
        ready.sort(key=lambda i: (bent[i]["lo"], bent[i]["hi"]))
        i = ready[0]
        remaining.discard(i)
        order.append(i)
        for j in above[i]:
            indeg[j] -= 1
    track = {}
    for i in order:
        a = bent[i]
        t = 0
        for j, tj in track.items():
            b = bent[j]
            overlap = a["lo"] <= b["hi"] + 1 and b["lo"] <= a["hi"] + 1
            if overlap or i in above[j]:
                t = max(t, tj + 1)
        track[i] = t
        a["track"] = t
    return max(track.values()) + 1


# ---------------------------------------------------------------------- export for the app

_BOX_CACHE: dict = {}
_WEIGHT = {"LIGHT": 1, "SINGLE": 1, "HEAVY": 2, "DOUBLE": 3}
_DIRS = {"UP": "n", "DOWN": "s", "LEFT": "w", "RIGHT": "e", "VERTICAL": "ns", "HORIZONTAL": "ew"}


def box_strokes(ch: str):
    """Describe a box-drawing character as strokes so the app can draw it crisply.

    -> {"n": w, "e": w, "s": w, "w": w, "dash": k, "arc": bool} with weights
       1 light, 2 heavy, 3 double; or None for anything that is not a line glyph.
    """
    if ch in _BOX_CACHE:
        return _BOX_CACHE[ch]
    import unicodedata

    res = None
    try:
        name = unicodedata.name(ch)
    except ValueError:
        name = ""
    if name.startswith("BOX DRAWINGS ") and "DIAGONAL" not in name:
        s = name[len("BOX DRAWINGS "):]
        dash = 0
        for word, k in (("DOUBLE DASH", 2), ("TRIPLE DASH", 3), ("QUADRUPLE DASH", 4)):
            if word in s:
                dash, s = k, s.replace(word, "").strip()
        arc = " ARC " in f" {s} "
        s = s.replace("ARC", "").strip()
        arms = {"n": 0, "e": 0, "s": 0, "w": 0}
        groups = [g.split() for g in s.split(" AND ")]
        lead = next((_WEIGHT[g[0]] for g in groups[:1] if g and g[0] in _WEIGHT), 0)
        for g in groups:
            weight = next((_WEIGHT[t] for t in g if t in _WEIGHT), 0) or lead or 1
            for t in g:
                for d in _DIRS.get(t, ""):
                    arms[d] = weight
        if any(arms.values()):
            res = {**arms, "dash": dash, "arc": arc}
    _BOX_CACHE[ch] = res
    return res


def term_json(tg: TermGraph, changed=()):
    """The character canvas as compact JSON: rows of text plus style/owner runs."""
    styles, style_ix = [], {}
    owners, owner_ix = [], {}
    rows, runs = [], []
    used = set()
    for y in range(tg.height):
        row = tg.chars[y]
        rows.append("".join(row))
        rr = []
        cur = None
        for x in range(tg.width):
            ch = row[x]
            used.add(ch)
            o = tg.owner[y][x]
            if o is None:
                key_o = -1
            else:
                k = o
                if k not in owner_ix:
                    if o[0] == "e":
                        e = tg.edges[o[1]]
                        owner_ix[k] = len(owners)
                        owners.append(["e", e.source, e.target, e.kind, "cycle" in e.flags])
                    else:
                        owner_ix[k] = len(owners)
                        owners.append([o[0], o[1]])
                key_o = owner_ix[k]
            _, fg, bg, bold = tg.cell_style(x, y)
            st = (fg, bg, bold)
            if st not in style_ix:
                style_ix[st] = len(styles)
                styles.append(["#%02x%02x%02x" % fg if fg else None, "#%02x%02x%02x" % bg if bg else None, bool(bold)])
            key = (style_ix[st], key_o)
            if cur and cur[2] == key[0] and cur[3] == key[1]:
                cur[1] += 1
            else:
                cur = [x, 1, key[0], key[1]]
                rr.append(cur)
        runs.append(rr)
    boxes = {}
    for nid, (x, y, w, h) in tg.boxes.items():
        n = tg.nodes[nid]
        col = tg.colors.get(n.group, MUTED)
        boxes[nid] = [x, y, w, h, "#%02x%02x%02x" % col, "cycle" in n.flags or n.kind == "missing", n.kind]
    glyphs = {ch: box_strokes(ch) for ch in used if box_strokes(ch)}
    return {"w": tg.width, "h": tg.height, "rows": rows, "runs": runs, "styles": styles, "owners": owners,
            "boxes": boxes, "box": glyphs, "changed": [c for c in changed if c in tg.boxes]}
