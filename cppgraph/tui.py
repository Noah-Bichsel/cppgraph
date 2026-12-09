"""Interactive terminal UI.

Full-screen, truecolor (with a 256-colour fallback), mouse aware. Reuses the
same model, views and descriptions as the web app, rendered with
:mod:`termrender`.
"""

from __future__ import annotations

import codecs
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import termios
import textwrap
import threading
import time
import tty

from . import graph
from .graph import EDGE_KINDS, NODE_KINDS, VIEW_KINDS, VIEW_TITLES, VIEWS
from .project import Project
from . import system
from .termrender import (AMBER, DIM, END_GLYPHS, FAINT, GLYPHS, GREEN, MUTED, RED, TEXT, E, W, Sgr, TermGraph,
                         hex_rgb, supports_truecolor)

BAR_BG = (22, 27, 36)
BAR_BG_2 = (31, 38, 50)
PANEL_BG = (15, 19, 27)
ACCENT = (110, 168, 254)
SEV_COL = {"error": RED, "warning": AMBER, "info": ACCENT}
SEV_ICON = {"error": "✖", "warning": "▲", "info": "●"}


# ---------------------------------------------------------------------- terminal


class Terminal:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.out = sys.stdout
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.resized = False
        self.saved = None
        self.wake_r, self.wake_w = os.pipe()

    def __enter__(self):
        self.saved = termios.tcgetattr(self.fd)
        tty.setraw(self.fd)
        self.write("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?2004h\x1b[2J")
        self.old_winch = signal.signal(signal.SIGWINCH, self._on_winch)
        return self

    def __exit__(self, *exc):
        self.write("\x1b[?2004l\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[?7h\x1b[0m\x1b[?25h\x1b[?1049l")
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        signal.signal(signal.SIGWINCH, self.old_winch)

    def suspend(self):
        self.write("\x1b[?2004l\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[?7h\x1b[0m\x1b[?25h\x1b[?1049l")
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

    def resume(self):
        tty.setraw(self.fd)
        self.write("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?2004h\x1b[2J")

    def _on_winch(self, *_):
        self.resized = True
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    def write(self, s: str):
        data = s.encode("utf-8", "replace")
        while data:
            try:
                n = os.write(self.out.fileno(), data)
                data = data[n:]
            except InterruptedError:
                continue
            except BlockingIOError:
                time.sleep(0.001)

    def size(self):
        try:
            sz = os.get_terminal_size(self.out.fileno())
            return max(40, sz.columns), max(12, sz.lines)
        except OSError:
            return 100, 30

    def read(self, timeout: float) -> list:
        try:
            r, _, _ = select.select([self.fd, self.wake_r], [], [], timeout)
        except InterruptedError:
            r = []
        events = []
        if self.wake_r in r:
            os.read(self.wake_r, 64)
        if self.fd in r:
            data = os.read(self.fd, 8192)
            text = self.decoder.decode(data)
            # A lone ESC may be the start of a sequence: give it a moment.
            if text.endswith("\x1b"):
                r2, _, _ = select.select([self.fd], [], [], 0.03)
                if r2:
                    text += self.decoder.decode(os.read(self.fd, 8192))
            events.extend(parse_input(text))
        if self.resized:
            self.resized = False
            events.append(("resize",))
        return events


_CSI_RE = re.compile(r"\x1b\[([\d;?]*)([A-Za-z~])")
_MOUSE_RE = re.compile(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
_CSI_KEYS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end", "Z": "S-tab",
             "P": "f1", "Q": "f2", "R": "f3", "S": "f4"}
_TILDE_KEYS = {"1": "home", "7": "home", "4": "end", "8": "end", "5": "pgup", "6": "pgdn", "3": "delete", "2": "insert"}


def parse_input(text: str) -> list:
    events = []
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\x1b":
            if text.startswith("\x1b[200~", i):
                end = text.find("\x1b[201~", i + 6)
                end = n if end < 0 else end
                events.append(("paste", text[i + 6:end]))
                i = end + 6
                continue
            m = _MOUSE_RE.match(text, i)
            if m:
                b, x, y = int(m.group(1)), int(m.group(2)) - 1, int(m.group(3)) - 1
                events.append(("mouse", b, x, y, m.group(4) == "M"))
                i = m.end()
                continue
            m = _CSI_RE.match(text, i)
            if m:
                params, final = m.group(1), m.group(2)
                if final == "~":
                    name = _TILDE_KEYS.get(params.split(";")[0], "")
                else:
                    name = _CSI_KEYS.get(final, "")
                mod = params.split(";")[1] if ";" in params else ""
                prefix = {"2": "S-", "3": "M-", "4": "S-M-", "5": "C-", "6": "C-S-"}.get(mod, "")
                if name:
                    events.append(("key", prefix + name))
                i = m.end()
                continue
            if i + 2 < n + 1 and i + 1 < n and text[i + 1] == "O" and i + 2 < n:
                name = _CSI_KEYS.get(text[i + 2], "")
                if name:
                    events.append(("key", name))
                i += 3
                continue
            if i + 1 < n and text[i + 1] != "\x1b":
                events.append(("key", "M-" + text[i + 1]))
                i += 2
                continue
            events.append(("key", "esc"))
            i += 1
            continue
        if c in "\r\n":
            events.append(("key", "enter"))
        elif c == "\t":
            events.append(("key", "tab"))
        elif c in "\x7f\x08":
            events.append(("key", "backspace"))
        elif c == "\x03":
            events.append(("key", "C-c"))
        elif ord(c) < 32:
            events.append(("key", "C-" + chr(ord(c) + 96)))
        else:
            events.append(("char", c))
        i += 1
    return events


# ---------------------------------------------------------------------- screen


class Screen:
    def __init__(self, w, h):
        self.w, self.h = w, h
        blank = (" ", None, None, False)
        self.rows = [[blank] * w for _ in range(h)]
        self.prev: list[str] | None = None

    def resize(self, w, h):
        self.__init__(w, h)

    def clear(self):
        blank = (" ", None, None, False)
        self.rows = [[blank] * self.w for _ in range(self.h)]

    def put(self, x, y, text, fg=None, bg=None, bold=False, maxw=None):
        if not (0 <= y < self.h):
            return x
        row = self.rows[y]
        limit = self.w if maxw is None else min(self.w, x + maxw)
        for ch in text:
            if x >= limit:
                break
            if x >= 0:
                row[x] = (ch, fg, bg, bold)
            x += 1
        return x

    def fill(self, x, y, w, h, bg=None, fg=None, ch=" "):
        for yy in range(max(0, y), min(self.h, y + h)):
            row = self.rows[yy]
            for xx in range(max(0, x), min(self.w, x + w)):
                row[xx] = (ch, fg, bg, False)

    def box(self, x, y, w, h, fg, bg, title=None):
        self.fill(x, y, w, h, bg)
        self.put(x, y, "╭" + "─" * (w - 2) + "╮", fg, bg)
        for yy in range(y + 1, y + h - 1):
            self.put(x, yy, "│", fg, bg)
            self.put(x + w - 1, yy, "│", fg, bg)
        self.put(x, y + h - 1, "╰" + "─" * (w - 2) + "╯", fg, bg)
        if title:
            self.put(x + 2, y, f" {title} ", TEXT, bg, True)

    def flush(self, term: Terminal, sgr: Sgr):
        out = ["\x1b[?2026h"]
        lines = []
        for y, row in enumerate(self.rows):
            buf = []
            cur = None
            for ch, fg, bg, bold in row:
                st = (fg, bg, bold)
                if st != cur:
                    buf.append(sgr.style(fg, bg, bold))
                    cur = st
                buf.append(ch)
            lines.append("".join(buf))
        for y, line in enumerate(lines):
            if self.prev is None or y >= len(self.prev) or self.prev[y] != line:
                out.append(f"\x1b[{y + 1};1H{line}")
        out.append("\x1b[0m\x1b[?2026l")
        self.prev = lines
        term.write("".join(out))


# ---------------------------------------------------------------------- app


class ViewState:
    def __init__(self, view):
        self.view = view
        self.kinds = set(VIEW_KINDS[view]) - graph.DEFAULT_OFF[view]
        self.libs = True
        self.enums = True
        self.isolated = True
        self.focus = None
        self.depth = 1
        self.direction = "both"
        self.selected = None
        self.vx = None
        self.vy = None
        self.zoom = 1.0  # canvas cells per screen cell; 1 = full detail


class TuiApp:
    def __init__(self, project: Project, view="files", ascii_only=False, focus=None):
        self.project = project
        self.ascii = ascii_only
        self.states = {v: ViewState(v) for v in VIEWS}
        self.view = view if view in VIEWS else "files"
        self.tg: TermGraph | None = None
        self.version = -1
        self.sgr = Sgr(supports_truecolor(), True)
        self.overlay = None
        self.overlay_sel = 0
        self.search = None  # dict(text, results, sel)
        self.toast = None  # (text, colour, until)
        self.flash: dict = {}
        self.side_scroll = 0
        self.show_side = True
        # Side panel widths in columns, dragged by their left border and kept in ui.json.
        self.panel_w = {}
        try:
            saved = system.ui_prefs(project.root).get("panels") or {}
            self.panel_w = {k: saved[k] for k in ("tui_side", "tui_chat") if isinstance(saved.get(k), int)}
        except Exception:
            pass
        self.resizing = None  # "tui_side" / "tui_chat" while the border is being dragged
        self.border_click = 0.0
        self.quit = False
        self.dirty = True
        self.last_click = (0.0, None)
        self.drag = None
        self.last_tick = 0
        self.last_update = time.time()
        self.pending_focus = focus
        self.menu = None  # right-click menu: dict(x, y, items, sel)
        self.chips = []  # zoomed-out node labels on screen: (x, canvas row, width, nid)
        from .tui_chat import TuiChat

        self.chat = TuiChat(self)
        self.chat_cmds = []  # nodes Claude asked to show, run on the UI thread
        self.term = None

    # -- properties --------------------------------------------------------
    @property
    def st(self) -> ViewState:
        return self.states[self.view]

    @property
    def model(self):
        return self.project.model

    def wake(self):
        if self.term is not None:
            try:
                os.write(self.term.wake_w, b"c")
            except OSError:
                pass

    def notify(self, text, colour=GREEN, secs=3.5):
        self.toast = (text, colour, time.time() + secs)
        self.dirty = True

    # -- geometry ------------------------------------------------------------
    def geometry(self):
        W, H = self.screen.w, self.screen.h
        side_w = 0
        if self.chat.open:
            side_w = self.chat.width(W)
            if W >= 84 and "tui_chat" in self.panel_w:
                side_w = self.panel_limit(self.panel_w["tui_chat"], W, 36)
        elif self.show_side and W >= 96:
            side_w = min(52, max(38, W // 3))
            if "tui_side" in self.panel_w:
                side_w = self.panel_limit(self.panel_w["tui_side"], W, 28)
        cw = W - side_w
        return W, H, cw, H - 2, side_w

    @staticmethod
    def panel_limit(w, W, lo):
        return max(lo, min(int(w), W - 30))  # always leave the graph 30 columns

    def drag_border(self, b, x, y, pressed, cw, side_w, H):
        """Drag the side panel's left border to resize it; double-click it to reset. True if handled."""
        base = b & ~(4 | 8 | 16)
        motion = bool(b & 32)
        key = "tui_chat" if self.chat.open else "tui_side"
        if self.resizing:
            if motion:
                W = self.screen.w
                self.panel_w[self.resizing] = self.panel_limit(W - x, W, 36 if self.resizing == "tui_chat" else 28)
                self.clamp()
            elif not pressed:
                self.resizing = None
                self.save_panels()
            return True
        if (pressed and not motion and base == 0 and side_w and x == cw and 1 <= y < H - 1
                and self.menu is None and self.screen.w >= 84):
            now = time.time()
            if now - self.border_click < 0.4:
                self.panel_w.pop(key, None)
                self.save_panels()
                self.clamp()
                self.border_click = 0.0
                return True
            self.border_click = now
            self.resizing = key
            return True
        return False

    def save_panels(self):
        try:
            saved = dict(system.ui_prefs(self.project.root).get("panels") or {})
            for k in ("tui_side", "tui_chat"):
                saved.pop(k, None)
            saved.update(self.panel_w)
            system.save_ui_prefs(self.project.root, panels=saved)
        except Exception:
            pass

    def vsize(self):
        """How many canvas cells the graph area shows at the current zoom."""
        _, _, cw, mh, _ = self.geometry()
        k = self.st.zoom
        return int(cw * k), int(mh * k)

    def node_at_screen(self, sx, sy):
        """The node under screen column sx, graph-area row sy (0 = first row under the top bar)."""
        st = self.st
        if st.zoom == 1:
            return self.tg.node_at(st.vx + sx, st.vy + sy)
        for x0, y0, w, nid in reversed(self.chips):
            if y0 == sy and x0 <= sx < x0 + w:
                return nid
        return None

    def to_screen(self, cx, cy):
        st = self.st
        return int((cx - st.vx) / st.zoom), int((cy - st.vy) / st.zoom) + 1

    # -- zoom ----------------------------------------------------------------
    ZOOMS = (1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0)

    def fit_zoom(self):
        _, _, cw, mh, _ = self.geometry()
        return max(1.0, self.tg.width / max(1, cw - 2), self.tg.height / max(1, mh - 1))

    def zoom_to(self, k, ax=None, ay=None, quiet=False):
        """Zoom so the canvas point under screen cell (ax, ay) stays put."""
        _, _, cw, mh, _ = self.geometry()
        st = self.st
        k = max(1.0, min(k, max(self.ZOOMS[-1], self.fit_zoom())))
        if abs(k - st.zoom) < 1e-6:
            if not quiet:
                self.notify("Full detail" if k == 1 else "Zoomed out all the way", ACCENT, 1.5)
            return
        ax = cw // 2 if ax is None else ax
        ay = mh // 2 if ay is None else ay
        px, py = st.vx + ax * st.zoom, st.vy + ay * st.zoom
        st.zoom = k
        st.vx, st.vy = int(round(px - ax * k)), int(round(py - ay * k))
        self.clamp()
        self.dirty = True
        if not quiet:
            self.notify(f"Zoom {round(100 / k)}%" + ("" if k > 1 else " · full detail"), ACCENT, 1.5)

    def zoom_step(self, direction, ax=None, ay=None):
        cur = self.st.zoom
        levels = sorted(set(self.ZOOMS) | {round(self.fit_zoom(), 3)})
        if direction > 0:  # in: fewer canvas cells per screen cell
            smaller = [z for z in levels if z < cur - 1e-6]
            target = smaller[-1] if smaller else 1.0
        else:
            bigger = [z for z in levels if z > cur + 1e-6]
            target = bigger[0] if bigger else cur
        self.zoom_to(target, ax, ay)

    def zoom_fit(self):
        st, tg = self.st, self.tg
        if st.zoom > 1 and abs(st.zoom - self.fit_zoom()) < 0.01:
            self.zoom_to(1.0, quiet=True)
            if st.selected in tg.boxes:
                self.center_on(st.selected)
            self.notify("Zoom 100% · full detail", ACCENT, 1.5)
            return
        st.zoom = self.fit_zoom()
        vw, vh = self.vsize()
        st.vx, st.vy = (tg.width - vw) // 2, (tg.height - vh) // 2
        self.dirty = True
        self.notify(f"Whole graph · zoom {round(100 / st.zoom)}%" if st.zoom > 1 else "The whole graph already fits", ACCENT, 1.5)

    # -- graph ---------------------------------------------------------------
    def rebuild(self, recenter=False):
        st = self.st
        opts = dict(kinds=sorted(st.kinds), show_libs=st.libs, show_enums=st.enums, show_isolated=st.isolated,
                    focus=st.focus, depth=st.depth, direction=st.direction)
        self.tg = TermGraph(self.model, self.view, ascii_only=self.ascii, **opts)
        self.version = self.model.version
        if st.selected and st.selected not in self.tg.boxes:
            st.selected = None
        if recenter or st.vx is None:
            self.recenter()
        self.dirty = True

    def recenter(self):
        st = self.st
        cw, mh = self.vsize()
        tg = self.tg
        if st.selected and st.selected in tg.boxes:
            self.center_on(st.selected)
            return
        st.vx = (tg.width - cw) // 2
        st.vy = (tg.height - mh) // 2 if tg.height < mh else 0

    def center_on(self, nid):
        cw, mh = self.vsize()
        x, y = self.tg.center_of(nid)
        self.st.vx = x - cw // 2
        self.st.vy = y - mh // 2
        self.clamp()

    def ensure_visible(self, nid):
        cw, mh = self.vsize()
        x, y, w, h = self.tg.boxes[nid]
        st = self.st
        if x < st.vx + 2 or x + w > st.vx + cw - 2 or y < st.vy + 1 or y + h > st.vy + mh - 1:
            self.center_on(nid)

    def clamp(self):
        cw, mh = self.vsize()
        st, tg = self.st, self.tg
        st.vx = max(min(0, (tg.width - cw) // 2) - cw // 3, min(st.vx, max(0, tg.width - cw) + cw // 3))
        st.vy = max(min(0, (tg.height - mh) // 2) - mh // 3, min(st.vy, max(0, tg.height - mh) + mh // 3))

    def select(self, nid, center=False):
        self.st.selected = nid
        self.side_scroll = 0
        if nid and nid in self.tg.boxes:
            self.center_on(nid) if center else self.ensure_visible(nid)
        self.dirty = True

    def set_view(self, view):
        if view == self.view:
            return
        self.view = view
        self.side_scroll = 0
        self.rebuild()

    def set_focus(self, nid):
        st = self.st
        st.focus = nid
        if nid:
            st.selected = nid
        self.rebuild()
        if st.selected and st.selected in self.tg.boxes:
            self.center_on(st.selected)
        else:
            self.recenter()

    def navigate(self, nid, view):
        if view != self.view:
            self.view = view
        st = self.st
        if st.focus and nid != st.focus:
            st.focus = None
        self.rebuild()
        if nid not in self.tg.boxes:
            if not st.libs or not st.enums or not st.isolated:
                st.libs = st.enums = st.isolated = True
                self.rebuild()
        if nid in self.tg.boxes:
            self.select(nid, center=True)
        else:
            self.notify("That node is hidden by the current connection filters", AMBER)

    def walk(self, direction):
        tg = self.tg
        if not tg.boxes:
            return
        st = self.st
        cw, mh = self.vsize()
        if not st.selected or st.selected not in tg.boxes:
            cx, cy = st.vx + cw // 2, st.vy + mh // 2
            best = min(tg.boxes, key=lambda n: abs(tg.center_of(n)[0] - cx) + 2 * abs(tg.center_of(n)[1] - cy))
            self.select(best)
            return
        x0, y0 = tg.center_of(st.selected)
        vx, vy = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}[direction]
        best, score = None, None
        for nid in tg.boxes:
            if nid == st.selected:
                continue
            x, y = tg.center_of(nid)
            dx, dy = x - x0, (y - y0) * 2.5
            along = dx * vx + dy * vy
            if along <= 0:
                continue
            across = abs(dx * vy - dy * vx)
            s = along + across * (2.2 if vx else 0.5)
            if score is None or s < score:
                best, score = nid, s
        if best:
            self.select(best)

    # -- input ---------------------------------------------------------------
    def handle(self, ev):
        kind = ev[0]
        if kind == "resize":
            w, h = self.term.size()
            self.screen.resize(w, h)
            self.clamp()
            self.dirty = True
            return
        if kind == "mouse":
            self.handle_mouse(*ev[1:])
            return
        key = ev[1]
        if kind == "paste":
            self.dirty = True
            if not self.chat.handle_paste(key) and self.search is not None:
                self.search["text"] += key.replace("\n", " ")
                self.handle_search("char", "")
            return
        if self.menu is None and self.search is None and self.chat.handle_key(kind, key):
            self.dirty = True
            return
        if self.menu is not None:
            self.handle_menu_key(kind, key)
            return
        if self.search is not None:
            self.handle_search(kind, key)
            return
        if self.overlay:
            if self.handle_overlay(kind, key):
                return
        st = self.st
        self.dirty = True
        if kind == "char":
            k = key
            if k == "q":
                self.quit = True
            elif k in "123":
                self.set_view(VIEWS[int(k) - 1])
            elif k == "/":
                self.search = {"text": "", "results": [], "sel": 0}
            elif k in "hH":
                self.pan(-8 if k == "h" else -30, 0)
            elif k in "lL":
                self.pan(8 if k == "l" else 30, 0)
            elif k in "kK":
                self.pan(0, -4 if k == "k" else -15)
            elif k in "jJ":
                self.pan(0, 4 if k == "j" else 15)
            elif k == "e":
                st.libs = not st.libs
                self.rebuild()
                self.notify(("Showing" if st.libs else "Hiding") + (" external base classes" if self.view == "types" else " libraries"), ACCENT)
            elif k == "n" and self.view == "types":
                st.enums = not st.enums
                self.rebuild()
                self.notify(("Showing" if st.enums else "Hiding") + " enums", ACCENT)
            elif k == "u":
                st.isolated = not st.isolated
                self.rebuild()
                self.notify(("Showing" if st.isolated else "Hiding") + " unconnected nodes", ACCENT)
            elif k == "c":
                if st.selected:
                    self.center_on(st.selected)
                else:
                    self.recenter()
            elif k in "+=":
                self.zoom_step(+1)
            elif k == "-":
                self.zoom_step(-1)
            elif k == "0":
                self.zoom_to(1.0)
            elif k == "z":
                self.zoom_fit()
            elif k == "]":
                if st.focus:
                    st.depth = min(9, st.depth + 1)
                    self.rebuild()
            elif k == "[":
                if st.focus:
                    st.depth = max(1, st.depth - 1)
                    self.rebuild()
            elif k == "d":
                if st.focus:
                    st.direction = {"both": "out", "out": "in", "in": "both"}[st.direction]
                    self.rebuild()
                    self.notify({"both": "Showing dependencies and dependents", "out": "Showing what it depends on",
                                 "in": "Showing what depends on it"}[st.direction], ACCENT)
            elif k == "g":
                self.overlay = "legend"
            elif k == "i":
                self.overlay = "insights"
                self.overlay_sel = 0
            elif k == "?":
                self.overlay = "help"
            elif k == "s":
                self.show_side = not self.show_side
                self.clamp()
            elif k in "oE":
                self.open_editor()
            elif k == "y":
                self.copy_path()
            elif k == "m":
                if st.selected and st.selected in self.tg.boxes:
                    x, y = self.to_screen(*self.tg.center_of(st.selected))
                    self.open_menu(st.selected, x, y + 1)
            elif k == "a":
                self.chat.focus()
                self.clamp()
            elif k == "C":
                self.chat.toggle()
            elif k == "T":
                self.notify("You are in the terminal version · the app window is `cppgraph`", ACCENT)
            elif k == "r":
                threading.Thread(target=self.project.refresh, kwargs={"force": True}, daemon=True).start()
                self.notify("Rescanning…", ACCENT)
            elif k == " ":
                if st.selected:
                    self.set_focus(None if st.focus == st.selected else st.selected)
            return
        if key in ("C-c",):
            self.quit = True
        elif key in ("left", "right", "up", "down"):
            self.walk(key)
        elif key.startswith("S-") and key[2:] in ("left", "right", "up", "down"):
            d = key[2:]
            self.pan({"left": -20, "right": 20}.get(d, 0), {"up": -8, "down": 8}.get(d, 0))
        elif key == "enter":
            if st.selected:
                self.set_focus(None if st.focus == st.selected else st.selected)
        elif key in ("esc", "backspace"):
            if st.focus:
                self.set_focus(None)
            elif st.selected:
                st.selected = None
                self.side_scroll = 0
        elif key == "tab":
            self.set_view(VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)])
        elif key == "S-tab":
            self.set_view(VIEWS[(VIEWS.index(self.view) - 1) % len(VIEWS)])
        elif key == "pgdn":
            self.side_scroll += 10
        elif key == "pgup":
            self.side_scroll = max(0, self.side_scroll - 10)
        elif key == "home":
            self.recenter()

    def pan(self, dx, dy):
        k = self.st.zoom
        self.st.vx += int(round(dx * k))
        self.st.vy += int(round(dy * k))
        self.clamp()
        self.dirty = True

    def handle_mouse(self, b, x, y, pressed):
        _, H, cw, mh, side_w = self.geometry()
        st = self.st
        base = b & ~(4 | 8 | 16)
        self.dirty = True
        if self.drag_border(b, x, y, pressed, cw, side_w, H):
            return
        if self.chat.open and x >= cw and 1 <= y < H - 1 and self.menu is None and not self.drag:
            if pressed and not (b & 32):
                self.chat.handle_mouse(base, x, y, cw)
            return
        if pressed and base == 0 and not (b & 32) and self.chat.typing:
            self.chat.typing = False  # clicking the graph gives the keyboard back to it
        on_canvas = 1 <= y < H - 1 and x < cw
        if base in (64, 65):
            step = -3 if base == 64 else 3
            if x >= cw and side_w:
                self.side_scroll = max(0, self.side_scroll + step)
            elif b & (16 | 8):  # Ctrl+wheel (or Alt+wheel): zoom around the pointer
                self.zoom_step(+1 if base == 64 else -1, x, y - 1)
            elif b & 4:
                self.pan(step * 3, 0)
            else:
                self.pan(0, step)
            return
        if base in (66, 67):
            self.pan(-6 if base == 66 else 6, 0)
            return
        motion = bool(b & 32)
        if motion and self.drag and base in (0, 1, 32, 33):
            d = self.drag
            if (x, y) != (d[0], d[1]):
                d[4] = True
            k = st.zoom
            st.vx = d[2] - int(round((x - d[0]) * k))
            st.vy = d[3] - int(round((y - d[1]) * k))
            self.clamp()
            return
        if not pressed:
            d, self.drag = self.drag, None
            if d and not d[4] and st.selected:
                # A click on empty space (not a drag) clears the selection.
                st.selected = None
                self.side_scroll = 0
            return
        ctrl = bool(b & 16)
        if self.menu is not None:
            self.handle_menu_click(base, x, y)
            return
        if base == 2 and on_canvas:
            nid = self.node_at_screen(x, y - 1)
            if ctrl and nid:
                self.select(nid)
                self.open_editor(nid)
            else:
                if nid:
                    self.select(nid)
                self.open_menu(nid, x, y)
            return
        if base == 0 and on_canvas:
            nid = self.node_at_screen(x, y - 1)
            if nid and ctrl:
                self.select(nid)
                self.open_editor(nid)
                return
            if nid:
                now = time.time()
                if self.last_click[1] == nid and now - self.last_click[0] < 0.4:
                    self.set_focus(None if st.focus == nid else nid)
                    self.last_click = (0.0, None)
                    return
                self.last_click = (now, nid)
                self.select(nid)
            else:
                self.drag = [x, y, st.vx, st.vy, False]
        elif base == 0 and y == 0:
            # Click on a view tab.
            for v, (x0, x1) in getattr(self, "tab_spans", {}).items():
                if x0 <= x < x1:
                    self.set_view(v)
        elif base == 0 and x >= cw and side_w:
            target = getattr(self, "side_links", {}).get(y)
            if target:
                self.navigate(*target)

    def handle_search(self, kind, key):
        s = self.search
        self.dirty = True
        if kind == "char":
            s["text"] += key
        elif key == "backspace":
            s["text"] = s["text"][:-1]
        elif key == "esc":
            self.search = None
            return
        elif key in ("down", "tab"):
            s["sel"] = min(len(s["results"]) - 1, s["sel"] + 1) if s["results"] else 0
            return
        elif key in ("up", "S-tab"):
            s["sel"] = max(0, s["sel"] - 1)
            return
        elif key == "enter":
            res = s["results"]
            self.search = None
            if res:
                r = res[min(s["sel"], len(res) - 1)]
                self.navigate(r["id"], r["view"])
            return
        else:
            return
        s["results"] = graph.search(self.model, s["text"], limit=8) if s["text"].strip() else []
        s["sel"] = 0

    def handle_overlay(self, kind, key) -> bool:
        self.dirty = True
        if key in ("esc", "q") or (kind == "char" and key in ("g", "?") and self.overlay in ("legend", "help")):
            self.overlay = None
            return True
        if self.overlay == "legend":
            if kind == "char" and key.isdigit():
                kinds = VIEW_KINDS[self.view]
                i = int(key) - 1
                if 0 <= i < len(kinds):
                    st = self.st
                    st.kinds.symmetric_difference_update({kinds[i]})
                    self.rebuild()
                return True
            if kind == "char" and key in "enu":
                return False
            return True
        if self.overlay == "insights":
            ins = self.model.insights
            if key == "down":
                self.overlay_sel = min(len(ins) - 1, self.overlay_sel + 1)
            elif key == "up":
                self.overlay_sel = max(0, self.overlay_sel - 1)
            elif key == "enter" and ins:
                i = ins[self.overlay_sel]
                self.overlay = None
                if i.nodes:
                    self.navigate(i.nodes[0], i.view)
            elif kind == "char" and key == "i":
                self.overlay = None
            return True
        if self.overlay == "help":
            return True
        return False

    def _node_file(self, nid=None):
        nid = nid or self.st.selected
        if not nid:
            self.notify("Select a node first", AMBER)
            return None, None
        n = self.model.nodes.get(nid)
        if not n or not n.path:
            self.notify(f"{n.label if n else 'This node'} has no file", AMBER)
            return n, None
        return n, os.path.join(self.model.root, n.path)

    def open_editor(self, nid=None):
        n, full = self._node_file(nid)
        if not full:
            return
        self.open_file(full, n.line or 1, n.label)

    def open_file(self, full, line=1, label=None):
        label = label or os.path.basename(full)
        argv, name, _pats, in_term = system.editor_command(full, line)
        if not argv:
            self.notify("No editor found: set CPPGRAPH_EDITOR or choose one in the app (Ctrl+,)", RED)
            return
        if in_term:
            # A terminal editor takes over this terminal and gives it back when it quits.
            self.term.suspend()
            try:
                subprocess.call(argv)
            finally:
                self.term.resume()
                self.screen.prev = None
            return
        prefer = [self.model.name, os.path.basename(self.model.root)]
        r = system.open_in_editor(full, line, prefer=prefer, in_terminal_ok=False)
        if r.get("ok"):
            self.notify(f"Opened {label}:{line} in {r.get('editor')}")
        else:
            self.notify(f"Could not open {name}: {r.get('error')}", RED)

    def copy_path(self, nid=None):
        n, full = self._node_file(nid)
        text = full or (n.label if n else None)
        if not text:
            return
        if system.copy_text(text, term_write=self.term.write):
            self.notify(f"Copied {text if len(text) < 60 else '…' + text[-58:]}")

    def reveal(self, nid=None):
        n, full = self._node_file(nid)
        if full and system.reveal(full):
            self.notify(f"Showing {os.path.basename(full)} in the file manager")

    # -- right-click menu -----------------------------------------------------------
    def open_menu(self, nid, x, y):
        st = self.st
        items = []
        if nid:
            n = self.model.nodes[nid]
            has_file = bool(n.path)
            items = [
                ("Open in editor", "Ctrl+RClick  o", has_file, lambda: self.open_editor(nid)),
                ("Leave focus" if st.focus == nid else "Focus on this", "Enter", True,
                 lambda: self.set_focus(None if st.focus == nid else nid)),
                ("Only what it depends on", "", True, lambda: self._focus_dir(nid, "out")),
                ("Only what depends on it", "", True, lambda: self._focus_dir(nid, "in")),
                None,
                ("Copy path", "y", has_file, lambda: self.copy_path(nid)),
                ("Show in file manager", "", has_file, lambda: self.reveal(nid)),
            ]
            title = n.label
        else:
            items = [
                ("Centre", "c", True, self.recenter),
                ("Leave focus", "Esc", bool(st.focus), lambda: self.set_focus(None)),
                ("Legend", "g", True, lambda: setattr(self, "overlay", "legend")),
                ("Insights", "i", True, lambda: setattr(self, "overlay", "insights")),
                ("Rescan", "r", True, lambda: threading.Thread(target=self.project.refresh, kwargs={"force": True}, daemon=True).start()),
                ("Keys", "?", True, lambda: setattr(self, "overlay", "help")),
            ]
            title = None
        sel = next(i for i, it in enumerate(items) if it and it[2])
        self.menu = {"x": x, "y": y, "items": items, "sel": sel, "title": title}
        self.dirty = True

    def _focus_dir(self, nid, direction):
        self.st.direction = direction
        self.set_focus(nid)

    def _menu_rect(self):
        m = self.menu
        w = max(len(it[0]) + len(it[1]) + 8 for it in m["items"] if it)
        if m["title"]:
            w = max(w, len(m["title"]) + 6)
        h = len(m["items"]) + 2 + (2 if m["title"] else 0)
        W, H = self.screen.w, self.screen.h
        x = max(0, min(m["x"], W - w - 1))
        y = max(1, min(m["y"], H - h - 1))
        return x, y, w, h

    def _menu_run(self, i):
        it = self.menu["items"][i]
        self.menu = None
        self.dirty = True
        if it and it[2]:
            it[3]()

    def handle_menu_key(self, kind, key):
        m = self.menu
        self.dirty = True
        items = m["items"]
        if key in ("esc", "q") or (kind == "char" and key == "q"):
            self.menu = None
        elif key in ("down", "tab"):
            i = m["sel"]
            for _ in items:
                i = (i + 1) % len(items)
                if items[i] and items[i][2]:
                    break
            m["sel"] = i
        elif key in ("up", "S-tab"):
            i = m["sel"]
            for _ in items:
                i = (i - 1) % len(items)
                if items[i] and items[i][2]:
                    break
            m["sel"] = i
        elif key == "enter" or (kind == "char" and key == " "):
            self._menu_run(m["sel"])

    def handle_menu_click(self, base, x, y):
        mx, my, w, h = self._menu_rect()
        top = my + 1 + (2 if self.menu["title"] else 0)
        if base == 0 and mx <= x < mx + w and top <= y < top + len(self.menu["items"]):
            self._menu_run(y - top)
        else:
            self.menu = None

    def draw_menu(self):
        m = self.menu
        scr = self.screen
        x, y, w, h = self._menu_rect()
        scr.box(x, y, w, h, BAR_BG_2, PANEL_BG)
        yy = y + 1
        if m["title"]:
            scr.put(x + 2, yy, m["title"], TEXT, PANEL_BG, True, maxw=w - 4)
            scr.put(x, yy + 1, ("├" if not self.ascii else "+") + "─" * (w - 2) + ("┤" if not self.ascii else "+"), BAR_BG_2, PANEL_BG)
            yy += 2
        for i, it in enumerate(m["items"]):
            if it is None:
                scr.put(x, yy, ("├" if not self.ascii else "+") + "─" * (w - 2) + ("┤" if not self.ascii else "+"), BAR_BG_2, PANEL_BG)
            else:
                label, keys, enabled, _ = it
                sel = i == m["sel"]
                bg = ACCENT if sel else PANEL_BG
                fg = (10, 14, 20) if sel else (TEXT if enabled else DIM)
                scr.fill(x + 1, yy, w - 2, 1, bg)
                scr.put(x + 2, yy, label, fg, bg, sel)
                scr.put(x + w - 2 - len(keys), yy, keys, (10, 14, 20) if sel else FAINT, bg)
            yy += 1

    # -- drawing --------------------------------------------------------------
    def draw(self):
        scr = self.screen
        scr.clear()
        W, H, cw, mh, side_w = self.geometry()
        st, tg = self.st, self.tg
        now = time.time()
        flash = {k for k, until in self.flash.items() if until > now}
        active = st.selected if st.selected in tg.boxes else None
        near = tg.neighbours(active) if active else None
        # canvas
        rows = scr.rows
        self.chips = []
        if st.zoom > 1:
            self.draw_zoomed(cw, mh, active, near, flash)
        for sy in (range(mh) if st.zoom == 1 else ()):
            cy = st.vy + sy
            row = rows[sy + 1]
            if not (0 <= cy < tg.height):
                continue
            for sx in range(cw):
                cx = st.vx + sx
                if 0 <= cx < tg.width:
                    ch, fg, bg, bold = tg.cell_style(cx, cy, active, near, flash)
                    if ch != " " or bg is not None:
                        row[sx] = (ch, fg, bg, bold)
        if not tg.boxes:
            msg = "Nothing to show: every connection kind in this view is hidden (press g)"
            scr.put(max(0, (cw - len(msg)) // 2), 1 + mh // 2, msg, MUTED)
        self.draw_scroll_hints(cw, mh)
        if side_w and self.chat.open:
            self.chat.draw(cw, side_w, H)
        elif side_w:
            self.draw_side(cw, side_w, H)
        self.draw_top(W)
        self.draw_status(W, H)
        if self.overlay == "legend":
            self.draw_legend(cw)
        elif self.overlay == "insights":
            self.draw_insights(W, H)
        elif self.overlay == "help":
            self.draw_help(W, H)
        if self.search is not None:
            self.draw_search(W, H)
        if self.menu is not None:
            self.draw_menu()
        scr.flush(self.term, self.sgr)
        self.dirty = False

    BRAILLE = {(0, 0): 0x01, (0, 1): 0x02, (0, 2): 0x04, (1, 0): 0x08, (1, 1): 0x10, (1, 2): 0x20, (0, 3): 0x40, (1, 3): 0x80}

    def draw_zoomed(self, cw, mh, active, near, flash):
        """Zoomed out: lines as fine braille dots, nodes as one-line coloured labels."""
        st, tg = self.st, self.tg
        rows = self.screen.rows
        k = st.zoom
        ox, oy = st.vx / k, st.vy / k
        dots = {}  # (sx, sy) -> [mask, colour, hot]
        order = sorted(range(len(tg.polys)), key=lambda i: active is not None and active in
                       (tg.edges[tg.polys[i][0]].source, tg.edges[tg.polys[i][0]].target))
        for i in order:
            ei, pts = tg.polys[i]
            e = tg.edges[ei]
            hot = active is not None and active in (e.source, e.target)
            col = RED if "cycle" in e.flags else tg.kind_rgb[e.kind]
            if active is not None and not hot:
                col = DIM
            for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                ax, ay = ((x0 + 0.5) / k - ox) * 2, ((y0 + 0.5) / k - oy) * 4
                bx, by = ((x1 + 0.5) / k - ox) * 2, ((y1 + 0.5) / k - oy) * 4
                n = int(max(abs(bx - ax), abs(by - ay))) + 1
                for t in range(n + 1):
                    dx, dy = int(ax + (bx - ax) * t / n), int(ay + (by - ay) * t / n)
                    sx, sy = dx // 2, dy // 4
                    if 0 <= sx < cw and 0 <= sy < mh:
                        cell = dots.get((sx, sy))
                        bit = self.BRAILLE[(dx % 2, dy % 4)]
                        if cell is None:
                            dots[(sx, sy)] = [bit, col, hot]
                        else:
                            cell[0] |= bit
                            if hot or not cell[2]:
                                cell[1], cell[2] = col, hot
        for (sx, sy), (mask, col, hot) in dots.items():
            ch = (":" if mask & 0x36 and mask & 0xC9 else ".") if self.ascii else chr(0x2800 | mask)
            rows[sy + 1][sx] = (ch, col, None, hot)

        def shade(c, f):
            return tuple(int(v * f) for v in c)

        # Lay the labels out per screen row: each starts at its scaled size and may grow
        # towards its full name into the free space halfway to its neighbours.
        by_row = {}
        for nid, (x, y, w, h) in tg.boxes.items():
            a = int(x / k - ox + 0.5)
            sy = int((y + 1.5) / k - oy)
            b = a + max(1, int(round(w / k)))
            if 0 <= sy < mh and b > -40 and a < cw + 40:
                by_row.setdefault(sy, []).append([a, b, nid])
        placed = []
        for sy, items in by_row.items():
            items.sort()
            for i, (a, b, nid) in enumerate(items):
                want = len(tg.nodes[nid].label) + 2
                lo = (items[i - 1][1] + a) // 2 + 1 if i else -10**6
                hi = (b + items[i + 1][0]) // 2 - 1 if i + 1 < len(items) else 10**6
                extra = max(0, want - (b - a))
                na = max(lo, a - extra // 2)
                nb = min(hi, na + max(b - a, want))
                na = max(lo, min(na, nb - want))
                if nb - na < b - a:
                    na, nb = a, b
                placed.append((sy, na, nb, nid))

        def rank(item):
            nid = item[3]
            return 2 if nid == active else 1 if near and nid in near else 0

        for sy, sx0, sx1, nid in sorted(placed, key=rank):
            n = tg.nodes[nid]
            width = sx1 - sx0
            gcol = RED if ("cycle" in n.flags or n.kind == "missing") else tg.colors.get(n.group, MUTED)
            dim = active is not None and nid != active and nid not in (near or ())
            if width >= 3:
                room = width - 2
                label = n.label if len(n.label) <= room else n.label[:room - 1] + "…"
                text = " " + label.center(room) + " "
                if nid == active:
                    fg, bg, bold = (10, 14, 20), gcol, True
                elif nid in flash:
                    fg, bg, bold = (10, 14, 20), GREEN, True
                elif dim:
                    fg, bg, bold = FAINT, shade(gcol, 0.14), False
                else:
                    fg, bg, bold = TEXT, shade(gcol, 0.32), False
            else:
                text = "●" if width == 1 else "■" * width
                fg, bg, bold = (ACCENT if nid == active else DIM if dim else gcol), None, nid == active
            row = rows[sy + 1]
            for i, ch in enumerate(text):
                xx = sx0 + i
                if 0 <= xx < cw:
                    row[xx] = (ch, fg, bg, bold)
            self.chips.append((sx0, sy, len(text), nid))

    def draw_scroll_hints(self, cw, mh):
        st, tg = self.st, self.tg
        scr = self.screen
        vw, vh = self.vsize()
        if st.vx > 0:
            scr.put(0, 1 + mh // 2, "◀", FAINT)
        if st.vx + vw < tg.width:
            scr.put(cw - 1, 1 + mh // 2, "▶", FAINT)
        if st.vy > 0:
            scr.put(cw // 2, 1, "▲", FAINT)
        if st.vy + vh < tg.height:
            scr.put(cw // 2, mh, "▼", FAINT)
        if st.zoom > 1:
            label = f" {round(100 / st.zoom)}% "
            scr.put(cw - len(label) - 1, mh, label, MUTED, BAR_BG)

    def draw_top(self, W):
        scr = self.screen
        scr.fill(0, 0, W, 1, BAR_BG)
        x = scr.put(1, 0, " ◆ cppgraph ", ACCENT, BAR_BG, True)
        x = scr.put(x, 0, f" {self.model.name} ", MUTED, BAR_BG)
        x += 1
        self.tab_spans = {}
        for i, v in enumerate(VIEWS):
            label = f" {i + 1} {VIEW_TITLES[v]} "
            if v == self.view:
                x1 = scr.put(x, 0, label, (10, 14, 20), ACCENT, True)
            else:
                x1 = scr.put(x, 0, label, TEXT, BAR_BG_2)
            self.tab_spans[v] = (x, x1)
            x = x1 + 1
        tg = self.tg
        x = scr.put(x + 1, 0, f"{len(tg.boxes)} nodes · {len(tg.edges)} connections", MUTED, BAR_BG)
        st = self.st
        live_ok = self.project.last_error is None
        ago = int(time.time() - self.last_update)
        ago_s = "just now" if ago < 5 else f"{ago}s ago" if ago < 60 else f"{ago // 60} min ago"
        txt = f"● live · updated {ago_s} " if W - x > 70 else "● live "
        live_x = W - len(txt) - 1
        scr.put(live_x, 0, txt, GREEN if live_ok else RED, BAR_BG)
        if st.focus and st.focus in self.model.nodes:
            dirs = {"both": "both ways", "out": "depends on", "in": "dependents"}[st.direction]
            pill = f" ◎ {self.model.nodes[st.focus].label} · depth {st.depth} · {dirs} "
            room = live_x - (x + 2) - 1
            if room > 12:
                if len(pill) > room:
                    pill = pill[: room - 2] + "… "
                scr.put(x + 2, 0, pill, (10, 14, 20), AMBER, True)

    def draw_status(self, W, H):
        scr = self.screen
        y = H - 1
        scr.fill(0, y, W, 1, BAR_BG)
        if self.toast and self.toast[2] > time.time():
            scr.put(1, y, " " + self.toast[0] + " ", self.toast[1], BAR_BG, True)
            return
        hints = [("←↑→↓", "select"), ("hjkl", "pan"), ("+-", "zoom"), ("⏎", "focus"), ("/", "search"), ("^RClick", "open in editor"),
                 ("RClick", "menu"), ("a", "ask Claude"), ("g", "legend"), ("i", "insights"), ("Tab", "view"), ("?", "help"), ("q", "quit")]
        if self.st.focus:
            hints[2:3] = [("⏎/Esc", "unfocus"), ("[ ]", "depth"), ("d", "direction")]
        x = 1
        for k, what in hints:
            if x + len(k) + len(what) + 3 > W:
                break
            x = scr.put(x, y, k, ACCENT, BAR_BG, True)
            x = scr.put(x + 1, y, what, MUTED, BAR_BG) + 2
        n_ins = len(self.model.insights)
        if n_ins:
            errs = sum(1 for i in self.model.insights if i.severity == "error")
            warns = sum(1 for i in self.model.insights if i.severity == "warning")
            txt = f" {errs}✖ {warns}▲ {n_ins} insights "
            if W - len(txt) - 1 > x:
                scr.put(W - len(txt) - 1, y, txt, RED if errs else AMBER if warns else MUTED, BAR_BG)

    # -- sidebar -------------------------------------------------------------------
    def side_lines(self, width):
        """List of (segments, link) where segments = [(text, fg, bold)]."""
        lines = []
        st = self.st
        model = self.model

        def add(segs, link=None):
            lines.append((segs, link))

        def wrap(text, fg=MUTED, indent=0, bold=False):
            for part in textwrap.wrap(text, max(10, width - indent)) or [""]:
                add([(" " * indent + part, fg, bold)])

        if st.selected and st.selected in model.nodes:
            d = graph.describe(model, st.selected, self.view)
            col = hex_rgb(d["color"]) if d["color"] else MUTED
            add([(d["kind_name"].upper(), col, True), ("  " + (d["group"] if not d["group"].startswith("(") else ""), MUTED, False)])
            add([(d["label"], TEXT, True)])
            if d["path"]:
                wrap(d["path"] + (f":{d['line']}" if d["line"] and d["line"] > 1 else ""), FAINT)
            elif d["sub"]:
                wrap(d["sub"], FAINT)
            add([("", None, False)])
            facts = [f for f in d["facts"] if f[0] != "Rebuilds"]
            row = []
            for k, v in facts:
                row.append((f"{k} ", MUTED, False))
                row.append((f"{v}   ", TEXT, True))
            if row:
                # wrap facts across lines
                cur, curw = [], 0
                for i in range(0, len(row), 2):
                    w = len(row[i][0]) + len(row[i + 1][0])
                    if curw + w > width and cur:
                        add(cur)
                        cur, curw = [], 0
                    cur += [row[i], row[i + 1]]
                    curw += w
                if cur:
                    add(cur)
            if d.get("impact_ratio") is not None:
                imp = next((f[1] for f in d["facts"] if f[0] == "Rebuilds"), "")
                barw = max(8, width - 2 - len(str(imp)) - 10)
                filled = round(d["impact_ratio"] * barw)
                colr = GREEN if d["impact_ratio"] < 0.3 else AMBER if d["impact_ratio"] < 0.6 else RED
                add([("Rebuilds ", MUTED, False), ("█" * filled, colr, False), ("░" * (barw - filled), DIM, False), (f" {imp}", TEXT, False)])
            for ins in d["insights"]:
                add([("", None, False)])
                add([(SEV_ICON[ins["severity"]] + " ", SEV_COL[ins["severity"]], True), (ins["title"], TEXT, True)])
                wrap(ins["detail"], MUTED, 2)
            for sec in d["sections"]:
                add([("", None, False)])
                kind = sec["kind"]
                if kind in EDGE_KINDS:
                    meta = EDGE_KINDS[kind]
                    line = GLYPHS[meta["tui"]][E | W] * 3
                    head = END_GLYPHS.get(meta["head"], ("", ""))[0] if meta["head"] else ""
                    sample = (line + head) if sec["dir"] == "out" else (head.replace("▼", "◀").replace("▾", "◂").replace("▽", "◁") + line)
                    add([(sample + " ", hex_rgb(meta["color"]), True), (sec["title"], TEXT, True), (f"  {len(sec['items'])}", FAINT, False)])
                else:
                    add([("─── ", MUTED, True), (sec["title"], TEXT, True), (f"  {len(sec['items'])}", FAINT, False)])
                for it in sec["items"]:
                    c = hex_rgb(it["color"]) if it.get("color") else MUTED
                    tags = []
                    for f in it.get("flags", []):
                        t = {"cycle": "cycle", "unused": "unused?", "via-fwd": "fwd only", "conditional": "#if",
                             "case-mismatch": "case!", "unlinked": "not linked", "missing": "missing"}.get(f)
                        if t:
                            tags.append(t)
                    note = it.get("note") or ""
                    segs = [("  ● ", c, False), (it["label"], TEXT, False)]
                    rest = width - 4 - len(it["label"])
                    if note and rest > 4:
                        segs.append(("  " + note[: rest - 3], FAINT, False))
                    if tags:
                        segs.append(("  " + " ".join(tags), RED if any(t in ("cycle", "unused?", "case!", "not linked", "missing") for t in tags) else AMBER, False))
                    add(segs, (it["id"], it.get("view") or self.view))
        else:
            s = graph.summary_json(model)
            stt = s["stats"]
            add([("PROJECT", ACCENT, True)])
            add([(s["name"], TEXT, True)])
            wrap(s["root"], FAINT)
            add([("", None, False)])
            for a, b in ((("Files", stt["files"]), ("Lines", stt["lines"])), (("Headers", stt["headers"]), ("Sources", stt["sources"])),
                         (("Types", stt["types"]), ("Modules", stt["modules"]))):
                add([(f"{a[0]:<9}", MUTED, False), (f"{a[1]:<9}", TEXT, True), (f"{b[0]:<9}", MUTED, False), (f"{b[1]}", TEXT, True)])
            add([("", None, False)])
            if s["compile_db"]:
                wrap(f"● compile_commands.json · {stt['translation_units']} translation units", GREEN)
            else:
                wrap("● no compile_commands.json, include paths are guessed", AMBER)
            if s["heavy"]:
                add([("", None, False)])
                add([("Most expensive headers to touch", TEXT, True)])
                for x in s["heavy"]:
                    barw = max(6, width - 24)
                    ratio = x["impact"] / max(1, x["of"])
                    filled = round(ratio * barw)
                    add([(f"  {x['label'][:16]:<17}", TEXT, False), ("█" * filled, hex_rgb(x["color"]) if x["color"] else MUTED, False),
                         ("░" * (barw - filled), DIM, False), (f" {x['impact']}", MUTED, False)], (x["id"], "files"))
            if model.insights:
                add([("", None, False)])
                add([("Insights", TEXT, True), ("  press i", FAINT, False)])
                for ins in model.insights[:12]:
                    add([(" " + SEV_ICON[ins.severity] + " ", SEV_COL[ins.severity], False), (ins.title[: width - 4], MUTED, False)],
                        (ins.nodes[0], ins.view) if ins.nodes else None)
            add([("", None, False)])
            add([("Select a node with the arrow keys or the", FAINT, False)])
            add([("mouse to see how it is connected.", FAINT, False)])
        return lines

    def draw_side(self, cw, side_w, H):
        scr = self.screen
        x0 = cw
        for y in range(1, H - 1):
            scr.put(x0, y, "┃" if self.resizing else "│", ACCENT if self.resizing else BAR_BG_2)
        width = side_w - 3
        lines = self.side_lines(width)
        avail = H - 3
        self.side_scroll = max(0, min(self.side_scroll, max(0, len(lines) - avail)))
        self.side_links = {}
        y = 2
        for segs, link in lines[self.side_scroll : self.side_scroll + avail]:
            x = x0 + 2
            for text, fg, bold in segs:
                x = scr.put(x, y, text, fg, None, bold, maxw=max(0, x0 + side_w - x))
            if link:
                self.side_links[y] = link
            y += 1
        if len(lines) > avail:
            pct = self.side_scroll / max(1, len(lines) - avail)
            scr.put(x0, 1 + int(pct * (H - 3)), "┃", MUTED)

    # -- overlays --------------------------------------------------------------------
    def draw_legend(self, cw):
        scr = self.screen
        kinds = VIEW_KINDS[self.view]
        st = self.st
        w = min(cw - 4, 104)
        desc_x = 2 + 1 + 1 + 2 + 8 + 2 + 20 + 6
        desc_w = max(16, w - desc_x - 3)
        wrapped = {k: textwrap.wrap(EDGE_KINDS[k]["desc"], desc_w) or [""] for k in kinds}
        note = textwrap.wrap("Red lines and boxes are part of an include cycle. Dashed lines mean "
                             "'only through a forward declaration' or 'only under #if'.", w - 4)
        h = sum(len(v) for v in wrapped.values()) + len(note) + 8
        x0, y0 = max(1, (cw - w) // 2), 3
        scr.box(x0, y0, w, h, BAR_BG_2, PANEL_BG, f"Connections · {VIEW_TITLES[self.view]}")
        y = y0 + 2
        for i, kind in enumerate(kinds):
            meta = EDGE_KINDS[kind]
            on = kind in st.kinds
            col = hex_rgb(meta["color"])
            line = GLYPHS[meta["tui"]][E | W] * 6
            head = END_GLYPHS[meta["head"]][0] if meta["head"] else " "
            tail = END_GLYPHS[meta["tail"]][0] if meta["tail"] and meta["tail"] != "bar" else line[0]
            x = scr.put(x0 + 2, y, f"{i + 1}", ACCENT, PANEL_BG, True)
            x = scr.put(x + 1, y, "■" if on else "□", col if on else FAINT, PANEL_BG)
            x = scr.put(x + 2, y, tail + line + head, col if on else DIM, PANEL_BG, True)
            x = scr.put(x + 2, y, f"{meta['name']:<20}", TEXT if on else FAINT, PANEL_BG, on)
            count = sum(1 for e in self.model.edges[self.view] if e.kind == kind)
            x = scr.put(x, y, f"{count:>4}  ", FAINT, PANEL_BG)
            for part in wrapped[kind]:
                scr.put(x, y, part, MUTED if on else DIM, PANEL_BG, maxw=x0 + w - 2 - x)
                y += 1
        y += 1
        node_line = "  ".join(f"{g} {NODE_KINDS[k]['name'].lower()}" for k, g in
                              (("header", "●"), ("source", "■"), ("lib", "◈"), ("module", "▣"), ("enum", "◆"), ("interface", "○"))
                              if (k in ("module",)) == (self.view == "modules") or self.view == "types" and k in ("enum", "interface"))
        scr.put(x0 + 2, y, "Boxes: " + node_line, MUTED, PANEL_BG, maxw=w - 4)
        y += 1
        for part in note:
            scr.put(x0 + 2, y, part, FAINT, PANEL_BG, maxw=w - 4)
            y += 1
        y += 1
        toggles = [("e", "libraries" if self.view != "types" else "external bases", st.libs), ("u", "unconnected", st.isolated)]
        if self.view == "types":
            toggles.append(("n", "enums", st.enums))
        x = x0 + 2
        x = scr.put(x, y, "number = toggle kind   ", MUTED, PANEL_BG)
        for k, label, on in toggles:
            x = scr.put(x, y, k, ACCENT, PANEL_BG, True)
            x = scr.put(x + 1, y, f"{label} {'on' if on else 'off'}   ", TEXT if on else FAINT, PANEL_BG)

    def draw_insights(self, W, H):
        scr = self.screen
        ins = self.model.insights
        w = min(W - 6, 110)
        h = min(H - 4, max(6, len(ins) * 2 + 8))
        x0, y0 = (W - w) // 2, 2
        scr.box(x0, y0, w, h, BAR_BG_2, PANEL_BG, f"Insights · {len(ins)}")
        if not ins:
            scr.put(x0 + 3, y0 + 2, "✔ No include cycles, redundant forward declarations or missing headers.", GREEN, PANEL_BG)
            return
        dw = w - 7

        def detail_lines(i, item):
            if i == self.overlay_sel:
                lines = textwrap.wrap(item.detail, dw) or [""]
                return lines + [f"→ {p}:{ln}" for p, ln in item.refs[:2]]
            d = item.detail
            return [d if len(d) <= dw else d[: dw - 1] + "…"]

        avail = h - 3
        sizes = [1 + len(detail_lines(i, it)) for i, it in enumerate(ins)]
        top = 0
        # Scroll so the selected item is fully visible, roughly centred.
        while top < self.overlay_sel and sum(sizes[top : self.overlay_sel + 1]) > avail * 2 // 3:
            top += 1
        y = y0 + 2
        for i in range(top, len(ins)):
            item = ins[i]
            if y + sizes[i] > y0 + 2 + avail:
                break
            sel = i == self.overlay_sel
            bg = BAR_BG_2 if sel else PANEL_BG
            scr.fill(x0 + 1, y, w - 2, sizes[i], bg)
            if sel:
                scr.put(x0 + 1, y, "▌", ACCENT, bg)
            scr.put(x0 + 2, y, SEV_ICON[item.severity], SEV_COL[item.severity], bg, True)
            scr.put(x0 + 4, y, item.title, TEXT, bg, True, maxw=w - 20)
            scr.put(x0 + w - 12, y, VIEW_TITLES[item.view], FAINT, bg)
            for j, line in enumerate(detail_lines(i, item)):
                scr.put(x0 + 4, y + 1 + j, line, FAINT if line.startswith("→") else MUTED, bg, maxw=w - 6)
            y += sizes[i]
        scr.put(x0 + 2, y0 + h - 1, " ↑↓ choose · ⏎ jump to it · Esc close ", FAINT, PANEL_BG)

    def draw_help(self, W, H):
        scr = self.screen
        keys = [
            ("← ↑ → ↓", "walk from node to node"), ("mouse", "click selects, drag pans, wheel scrolls"),
            ("h j k l / H J K L", "pan the canvas (shift: faster)"), ("Enter / Space / double-click", "focus on the selected node"),
            ("+ -  Ctrl+wheel", "zoom out / back in (0: 100%, z: whole graph)"), ("[ ]", "focus depth"), ("d", "focus direction: both / depends on / dependents"),
            ("Esc / click empty space", "leave focus / clear the selection"), ("1 2 3 / Tab", "Modules · Files · Types"),
            ("/", "search everything (↑↓ choose, ⏎ go)"), ("g", "legend: what each line means, toggle kinds"),
            ("e  u  n", "toggle libraries · unconnected · enums"), ("i", "insights: cycles, redundant includes…"),
            ("o  Ctrl+click  Ctrl+right-click", "open the file in your editor"), ("right-click  m", "menu for the node"),
            ("y", "copy the file path"), ("c", "centre on selection"),
            ("s", "toggle the side panel"), ("PgUp PgDn", "scroll the side panel"), ("r", "rescan now"),
            ("a / C", "ask Claude / show or hide the Claude panel"), ("in the Claude box", "⏎ send · Esc stop or back to the graph · ↑ last · ^N new chat"),
            ("q", "quit"),
        ]
        w = min(W - 6, 90)
        h = len(keys) + 6
        x0, y0 = (W - w) // 2, max(1, (H - h) // 2)
        scr.box(x0, y0, w, h, BAR_BG_2, PANEL_BG, "Keys")
        y = y0 + 2
        for k, what in keys:
            scr.put(x0 + 3, y, k, ACCENT, PANEL_BG, True)
            scr.put(x0 + 34, y, what, TEXT, PANEL_BG, maxw=w - 36)
            y += 1
        scr.put(x0 + 3, y + 1, "Updates live: save a file or rebuild and the graph follows.", FAINT, PANEL_BG)

    def draw_search(self, W, H):
        scr = self.screen
        s = self.search
        y = H - 1
        scr.fill(0, y, W, 1, BAR_BG_2)
        x = scr.put(1, y, " / ", (10, 14, 20), ACCENT, True)
        x = scr.put(x + 1, y, s["text"], TEXT, BAR_BG_2, True)
        scr.put(x, y, "█", ACCENT, BAR_BG_2)
        scr.put(W - 34, y, "↑↓ choose · ⏎ go · Esc cancel", FAINT, BAR_BG_2)
        res = s["results"]
        if not res:
            if s["text"].strip():
                scr.fill(1, y - 1, 30, 1, PANEL_BG)
                scr.put(2, y - 1, "No matches", MUTED, PANEL_BG)
            return
        w = min(W - 2, 90)
        top = y - len(res) - 1
        scr.fill(1, top, w, len(res) + 1, PANEL_BG)
        colors = graph.group_colors(self.model)
        for i, r in enumerate(res):
            yy = top + 1 + i
            bg = BAR_BG_2 if i == s["sel"] else PANEL_BG
            scr.fill(1, yy, w, 1, bg)
            c = hex_rgb(colors.get(r["group"], "#8b949e"))
            scr.put(3, yy, "●", c, bg)
            x = scr.put(5, yy, r["label"], TEXT, bg, i == s["sel"])
            x = scr.put(x + 2, yy, f"[{VIEW_TITLES[r['view']]}]", ACCENT, bg)
            scr.put(x + 2, yy, r["sub"] or "", FAINT, bg, maxw=w - (x + 2))

    # -- loop --------------------------------------------------------------------------
    def check_model(self):
        m = self.project.model
        if m.version != self.version:
            changed = [os.path.basename(p) for p in m.changed_files]
            self.rebuild()
            self.last_update = time.time()
            until = time.time() + 3.0
            for nid in m.changed:
                self.flash[nid] = until
            if changed and self.version > 1:
                more = f" +{len(changed) - 3} more" if len(changed) > 3 else ""
                self.notify(f"↻ Updated {', '.join(changed[:3])}{more}")
            if self.project.last_error:
                self.notify("Parse error, still showing the last good graph", RED, 6)

    def run(self):
        with Terminal() as term:
            self.term = term
            w, h = term.size()
            self.screen = Screen(w, h)
            self.rebuild(recenter=True)
            if self.pending_focus and self.pending_focus in self.model.nodes:
                nid = self.pending_focus
                view = next((v for v in VIEWS if nid in self.model.view_nodes.get(v, ())), self.view)
                self.view = view
                self.rebuild()
                self.set_focus(nid)
            elif self.pending_focus:
                hits = graph.search(self.model, self.pending_focus, limit=1)
                if hits:
                    self.view = hits[0]["view"]
                    self.rebuild()
                    self.set_focus(hits[0]["id"])
            from . import live

            self.live = live.LiveSession(self.project.root, "tui", self.model.name)
            try:
                self._loop(term)
            finally:
                self.live.close()

    def _sync_live(self):
        """Tell Claude what is selected, and do what Claude asked (select / focus a node)."""
        st = self.st
        self.live.update(view=self.view, selected=st.selected, focus=st.focus, name=self.model.name)
        for c in self.live.take_commands():
            nid = c.get("id")
            if not nid or nid not in self.model.nodes:
                continue
            if c.get("action") == "focus":
                if c.get("view") in VIEWS and c["view"] != self.view:
                    self.view = c["view"]
                    self.rebuild()
                self.set_focus(nid)
            else:
                self.navigate(nid, c.get("view") or self.view)
            self.notify(f"Claude is pointing at {self.model.nodes[nid].label}", ACCENT, 4)

    def _loop(self, term):
        last_live = 0.0
        while not self.quit:
            now = time.time()
            if now - last_live >= 0.25:
                last_live = now
                self._sync_live()
            while self.chat_cmds:
                from .tui_chat import apply_command

                apply_command(self, self.chat_cmds.pop(0))
                self.dirty = True
            if now - self.last_tick >= 1.0:
                self.last_tick = now
                self.dirty = True
                self.flash = {k: v for k, v in self.flash.items() if v > now}
            if self.dirty:
                self.draw()
            for ev in term.read(0.15):
                self.handle(ev)
                if self.quit:
                    break
            self.check_model()


def run_tui(project: Project, view="files", ascii_only=False, focus=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("cppgraph tui needs an interactive terminal. Use `cppgraph print` for plain output.")
    TuiApp(project, view=view, ascii_only=ascii_only, focus=focus).run()
