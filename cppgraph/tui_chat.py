"""The Claude panel of the terminal version.

Same conversation engine, limits and usage log as the app (see :mod:`assistant`); this file only
draws it into the TUI's screen buffer and handles typing.
"""

from __future__ import annotations

import os
import re
import time
import unicodedata

from . import assistant
from .graph import VIEWS
from .termrender import AMBER, FAINT, GREEN, MUTED, RED, TEXT

CLAUDE = (217, 119, 87)
ACCENT = (110, 168, 254)
PANEL = (13, 17, 24)
INPUT_BG = (24, 30, 41)
CODE_BG = (19, 24, 33)
USER_FG = (200, 214, 235)

_SRC_RE = re.compile(r"((?:[\w.+-]+/)*[\w.+-]+\.(?:h|hh|hpp|hxx|inl|ipp|tpp|c|cc|cpp|cxx|cmake|txt|glsl|hlsl|vert|frag|comp)):(\d+)")
_INLINE_RE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*")


def _w(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class TuiHost(assistant.Host):
    kind = "tui"

    def __init__(self, app):
        self.app = app

    def selection(self) -> dict:
        st = self.app.st
        return {"view": self.app.view, "selected": st.selected, "focus": st.focus}

    def show(self, nid, view, focus) -> bool:
        self.app.chat_cmds.append({"action": "focus" if focus else "select", "id": nid, "view": view})
        self.app.wake()
        return True


class TuiChat:
    def __init__(self, app):
        self.app = app
        self.open = False
        self.typing = False
        self.text = ""
        self.scroll = 0  # lines up from the bottom
        self.history: list[str] = []
        self.h_idx = None
        self.chat = None
        self.links = {}  # screen y -> [(x0, x1, target)]
        self.notice = None
        self.exclude = False

    # -- engine ------------------------------------------------------------------------
    def engine(self):
        if self.chat is None:
            self.chat = assistant.Chat(self.app.project, TuiHost(self.app))
            self.chat.listeners.append(self._on_event)
            self.history = [i["text"] for i in self.chat.items if i.get("role") == "user"]
        return self.chat

    def _on_event(self, ev):
        if ev.get("t") == "note" and ev.get("status") == "warn":
            self.notice = ev.get("text")
        if ev.get("t") == "start":
            self.notice = None
        self.app.dirty = True
        self.app.wake()

    # -- opening -------------------------------------------------------------------------
    def width(self, W) -> int:
        if W < 84:
            return W
        return max(44, min(96, int(W * 0.44)))

    def toggle(self):
        self.open = not self.open
        self.typing = self.open
        if self.open:
            self.engine()
        self.app.clamp()

    def focus(self):
        if not self.open:
            self.open = True
            self.engine()
            self.app.clamp()
        self.typing = True

    def needs_key(self) -> bool:
        return assistant.sdk_available() and assistant.get_key()[1] == "none"

    # -- input ---------------------------------------------------------------------------
    def handle_key(self, kind, key) -> bool:
        """True when the key was used by the chat."""
        if not self.open:
            return False
        if key in ("pgup", "pgdn") or key in ("C-up", "C-down"):
            self.scroll = max(0, self.scroll + (10 if key in ("pgup", "C-up") else -10))
            return True
        if not self.typing:
            return False
        chat = self.engine()
        if kind == "char":
            self.text += key
            self.h_idx = None
            return True
        if key == "enter":
            self.submit()
        elif key == "backspace":
            self.text = self.text[:-1]
        elif key == "C-w":
            self.text = re.sub(r"\S*\s*$", "", self.text)
        elif key == "C-u":
            self.text = ""
        elif key == "C-n":
            chat.reset()
            self.scroll = 0
            self.app.notify("New chat: Claude forgot the conversation", CLAUDE)
        elif key == "C-x":
            self.exclude = not self.exclude
        elif key == "up" and self.history and (not self.text or self.h_idx is not None):
            self.h_idx = len(self.history) - 1 if self.h_idx is None else max(0, self.h_idx - 1)
            self.text = self.history[self.h_idx]
        elif key == "down" and self.h_idx is not None:
            self.h_idx += 1
            if self.h_idx >= len(self.history):
                self.h_idx, self.text = None, ""
            else:
                self.text = self.history[self.h_idx]
        elif key == "esc":
            if chat.running:
                chat.stop()
            else:
                self.typing = False
        elif key == "tab":
            self.typing = False
        elif key == "C-c":
            if chat.running:
                chat.stop()
            elif self.text:
                self.text = ""
            else:
                return False
        return True

    def handle_paste(self, text: str) -> bool:
        if not (self.open and self.typing):
            return False
        self.text += text.replace("\r\n", "\n").replace("\r", "\n")
        return True

    def submit(self):
        text = self.text.strip()
        if not text:
            return
        if self.needs_key():
            r = assistant.save_key(text)
            self.text = ""
            if r["ok"]:
                t = assistant.test_key()
                self.app.notify("Key saved and working" if t["ok"] else "Key saved, but: " + t["error"], GREEN if t["ok"] else AMBER, 6)
            else:
                self.app.notify(r["error"], RED, 6)
            return
        chat = self.engine()
        st = self.app.st
        r = chat.send(text, {"view": self.app.view, "selected": None if self.exclude else st.selected, "focus": st.focus})
        if not r["ok"]:
            self.app.notify(r["error"], AMBER, 7)
            return
        self.history.append(text)
        self.h_idx = None
        self.text = ""
        self.scroll = 0
        self.exclude = False

    def handle_mouse(self, base, x, y, x0) -> bool:
        if base in (64, 65):
            self.scroll = max(0, self.scroll + (3 if base == 64 else -3))
            return True
        if base != 0:
            return True
        for a, b, target in self.links.get(y, ()):
            if a <= x < b:
                self.follow(target)
                return True
        if y >= self.app.screen.h - 4:
            self.typing = True
        return True

    def follow(self, target):
        kind, a, b = target
        app = self.app
        if kind == "src":
            model = app.model
            hits = sorted({n.path for n in model.nodes.values() if n.path and (n.path == a or n.path.endswith("/" + a))}, key=len)
            if not hits:
                app.notify(f"{a} is not in this project", AMBER)
                return
            app.open_file(os.path.join(model.root, hits[0]), int(b or 1))
        else:
            from . import graph

            hits = graph.search(app.model, a, limit=8)
            base = re.split(r"[/:]", a)[-1]
            hit = next((h for h in hits if h["label"] == a), None) or next((h for h in hits if h["label"] == base), None)
            if hit:
                app.navigate(hit["id"], hit["view"])
            else:
                app.notify(f"Nothing called {a} in the graph", AMBER)

    # -- drawing -------------------------------------------------------------------------
    def draw(self, x0, w, H):
        scr = self.app.screen
        self.links = {}
        scr.fill(x0, 1, w, H - 2, PANEL)
        for y in range(1, H - 1):
            scr.put(x0, y, "┃" if self.app.resizing else "│", ACCENT if self.app.resizing else (31, 38, 50), PANEL)
        x = x0 + 2
        inner = w - 4
        chat = self.engine()
        cfg = assistant.config()
        u = assistant.usage_summary()
        # header
        hx = scr.put(x, 1, "✳ Claude", CLAUDE, PANEL, True)
        model = assistant.MODEL_BY_ID[cfg["model"]]["short"]
        hx = scr.put(hx + 2, 1, model, MUTED, PANEL)
        lim = f"${u['today']:.2f}" + (f" / ${u['daily_usd']:.2f}" if u["daily_usd"] > 0 else "") + " today"
        col = RED if u["status"] == "over" else AMBER if u["status"] == "warn" else FAINT
        scr.put(x0 + w - len(lim) - 2, 1, lim, col, PANEL)
        scr.put(x, 2, "─" * inner, (31, 38, 50), PANEL)
        # body
        top, bottom = 3, H - 5
        lines = self.lines(inner, chat, u)
        avail = bottom - top
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - avail)))
        start = max(0, len(lines) - avail - self.scroll)
        for i, (segs, bg) in enumerate(lines[start : start + avail]):
            yy = top + i
            if bg:
                scr.fill(x, yy, inner, 1, bg)
            cx = x
            for text, fg, bold, link in segs:
                nx = scr.put(cx, yy, text, fg, bg or PANEL, bold, maxw=max(0, x + inner - cx))
                if link:
                    self.links.setdefault(yy, []).append((cx, nx, link))
                cx = nx
        if self.scroll:
            scr.put(x0 + w - 12, bottom, f" ↓ {self.scroll} more ", (10, 14, 20), MUTED)
        # context line
        st = self.app.st
        n = self.app.model.nodes.get(st.selected) if st.selected else None
        cy = H - 4
        scr.fill(x0 + 1, cy, w - 1, 1, PANEL)
        if n and not self.needs_key():
            if self.exclude:
                scr.put(x, cy, "◎ not sending the selection (Ctrl+X)", FAINT, PANEL)
            else:
                cx = scr.put(x, cy, "◎ Claude sees ", MUTED, PANEL)
                cx = scr.put(cx, cy, n.label, TEXT, PANEL, True, maxw=inner - 30)
                scr.put(cx + 1, cy, "(Ctrl+X: don't send)", FAINT, PANEL)
        # input
        iy = H - 3
        scr.fill(x0 + 1, iy, w - 1, 2, INPUT_BG)
        masked = self.needs_key()
        if self.typing:
            prompt = "key › " if masked else "› "
            shown = ("•" * len(self.text)) if masked else self.text.replace("\n", "⏎")
            room = inner - len(prompt) - 1
            if len(shown) > room:
                shown = "…" + shown[-(room - 1):]
            cx = scr.put(x, iy, prompt, CLAUDE, INPUT_BG, True)
            cx = scr.put(cx, iy, shown, TEXT, INPUT_BG)
            scr.put(cx, iy, "█", CLAUDE, INPUT_BG)
            hint = ("Esc stop" if chat.running else "⏎ send · Esc graph · ↑ last · ^N new chat") if not masked else "⏎ save the key · Esc cancel"
        else:
            scr.put(x, iy, "a to ask Claude" if not masked else "a to enter your API key", MUTED, INPUT_BG)
            hint = "C close · PgUp/PgDn scroll"
        scr.put(x, iy + 1, hint, FAINT, INPUT_BG, maxw=inner)

    def lines(self, width, chat, usage):
        out = []

        def blank():
            out.append(([], None))

        def para(text, fg=TEXT, bold=False, indent=0, bg=None, links=True):
            for row in self.wrap(text, width - indent, fg, bold, links):
                out.append(([(" " * indent, fg, False, None)] + row if indent else row, bg))

        if not assistant.sdk_available():
            para("Claude needs the Anthropic Python SDK. Install it, then restart cppgraph:", MUTED)
            blank()
            para("  sudo pacman -S python-anthropic", CLAUDE, True)
            return out
        if self.needs_key():
            para("Connect your Anthropic account", TEXT, True)
            blank()
            para("cppgraph talks to Claude with your own API key and bills your Anthropic account. "
                 "Create a key at console.anthropic.com → API keys, press a, paste it and press Enter. "
                 "It is saved in your system’s password store.", MUTED)
            blank()
            para("Or run `cppgraph assistant key` in a shell. Limits: `cppgraph assistant limits`. "
                 "Defaults: $2 a day, $20 a month, $0.50 per question.", FAINT)
            return out
        with chat.lock:
            items = [dict(i, parts=[dict(p) for p in i.get("parts", [])]) for i in chat.items]
            running = chat.running
        if self.notice:
            para("▲ " + self.notice, AMBER)
            blank()
        if usage["status"] == "over":
            para(("✖ " if usage["on_limit"] == "block" else "▲ ") + usage["message"] + " Change limits: cppgraph assistant limits",
                 RED if usage["on_limit"] == "block" else AMBER)
            blank()
        if not items:
            para("Ask about the project, or about what you selected. Claude can follow every connection to the "
                 "line that causes it, read your code and point you at nodes; it can't change your files.", MUTED)
            blank()
            n = self.app.model.nodes.get(self.app.st.selected) if self.app.st.selected else None
            ideas = ([f"Explain what {n.label} is for and why it's connected the way it is",
                      f"What would break if I changed {n.label}?"] if n else
                     ["Give me a tour of this project's architecture", "What are the biggest structural problems here?"])
            for t in ideas:
                para("  › " + t, FAINT)
            blank()
            para(f"{assistant.MODEL_BY_ID[assistant.config()['model']]['name']} · Ctrl+N new chat · "
                 "settings and limits: cppgraph assistant", FAINT)
            return out
        for idx, it in enumerate(items):
            if it["role"] == "user":
                if out:
                    blank()
                para(("› " + it["text"]), USER_FG, True, bg=None, links=False)
                if it.get("ctx"):
                    para(f"  about {it['ctx']}", FAINT, links=False)
                blank()
                continue
            live = running and idx == len(items) - 1
            parts = it.get("parts", [])
            for pi, p in enumerate(parts):
                last = pi == len(parts) - 1
                if p["type"] == "thinking":
                    if live and last:
                        para("∴ thinking…", FAINT)
                    elif p.get("text"):
                        para("∴ thought about it", FAINT)
                elif p["type"] == "tool":
                    icon = "…" if p.get("state") != "done" else "!" if p.get("error") else "◇"
                    para(f"{icon} {p.get('label') or p['name']}", RED if p.get("error") else MUTED)
                elif p["type"] == "text" and p.get("text"):
                    self.markdown(p["text"] + (" ▍" if live and last else ""), width, out)
            if live and not parts:
                para("… Claude is reading", FAINT)
            if it.get("note"):
                col = {"limit": AMBER, "refused": AMBER, "stopped": MUTED, "done": MUTED}.get(it.get("status"), RED)
                para(it["note"] + (" (press ↑ then ⏎ to try again)" if it.get("forgotten") else ""), col)
            if not live and it.get("cost"):
                para(f"${it['cost']:.3f} · {assistant.MODEL_BY_ID.get(it.get('model'), {}).get('short', it.get('model'))}", FAINT)
        return out

    def markdown(self, text, width, out):
        in_code = False
        for raw in text.split("\n"):
            if raw.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                line = raw.replace("\t", "    ")
                while True:
                    out.append(([(line[: width - 1], (190, 200, 215), False, None)], CODE_BG))
                    line = line[width - 1:]
                    if not line:
                        break
                continue
            m = re.match(r"^(#{1,4})\s+(.*)$", raw)
            if m:
                for row in self.wrap(m.group(2), width, TEXT, True):
                    out.append((row, None))
                continue
            m = re.match(r"^(\s*)([-*•]|\d+[.)])\s+(.*)$", raw)
            if m:
                bullet = "• " if not m.group(2)[0].isdigit() else m.group(2) + " "
                ind = min(len(m.group(1)), 6)
                rows = self.wrap(m.group(3), width - ind - len(bullet), TEXT)
                for i, row in enumerate(rows):
                    lead = " " * ind + (bullet if i == 0 else " " * len(bullet))
                    out.append(([(lead, CLAUDE if i == 0 else TEXT, False, None)] + row, None))
                continue
            if not raw.strip():
                if out and out[-1][0]:
                    out.append(([], None))
                continue
            for row in self.wrap(raw, width, TEXT):
                out.append((row, None))

    def wrap(self, text, width, fg, bold=False, links=True):
        """Word-wrap text with `code`, **bold** and path:line links into rows of segments."""
        width = max(8, width)
        tokens = []  # (word, fg, bold, link, space_after)
        pos = 0
        pieces = []
        for m in _INLINE_RE.finditer(text):
            pieces.append((text[pos:m.start()], fg, bold, False))
            if m.group(1) is not None:
                pieces.append((m.group(1), ACCENT, bold, True))
            else:
                pieces.append((m.group(2), fg, True, False))
            pos = m.end()
        pieces.append((text[pos:], fg, bold, False))
        for chunk, cfg, cbold, is_code in pieces:
            if not chunk:
                continue
            for word in re.split(r"(\s+)", chunk):
                if not word:
                    continue
                if word.isspace():
                    tokens.append((" ", cfg, cbold, None))
                    continue
                link = None
                col = cfg
                if links:
                    sm = _SRC_RE.search(word)
                    if sm:
                        link, col = ("src", sm.group(1), sm.group(2)), ACCENT
                    elif is_code and re.match(r"^[A-Za-z_~][\w:<>./-]*$", word):
                        link = ("ref", chunk.strip(), None) if len(chunk.split()) <= 2 else None
                tokens.append((word, col, cbold, link))
        rows, row, used = [], [], 0
        for word, col, b, link in tokens:
            n = sum(_w(c) for c in word)
            if word == " ":
                if row and used < width:
                    row.append((" ", col, b, None))
                    used += 1
                continue
            if used + n > width and row:
                while row and row[-1][0] == " ":
                    row.pop()
                rows.append(row)
                row, used = [], 0
            while n > width:  # very long word
                row.append((word[:width], col, b, link))
                rows.append(row)
                row, used = [], 0
                word = word[width:]
                n = len(word)
            row.append((word, col, b, link))
            used += n
        if row:
            rows.append(row)
        return rows or [[]]


def apply_command(app, c):
    nid = c.get("id")
    if not nid or nid not in app.model.nodes:
        return
    if c.get("action") == "focus":
        if c.get("view") in VIEWS and c["view"] != app.view:
            app.view = c["view"]
            app.rebuild()
        app.set_focus(nid)
    else:
        app.navigate(nid, c.get("view") or app.view)
    app.notify(f"Claude is pointing at {app.model.nodes[nid].label}", CLAUDE, 4)
    app.last_tick = time.time()
