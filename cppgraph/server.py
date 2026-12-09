"""Local web server behind the app window.

Binds to 127.0.0.1 only. Live updates go to the page over Server-Sent Events.
Endpoints with side effects (open in editor, reveal, launch a terminal) need a
per-run token in a custom header, so other web pages cannot trigger them.
"""

from __future__ import annotations

import json
import os
import secrets
import select
import socket
import shutil
import subprocess
import threading
import time
import webbrowser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import graph, system
from .project import Project

WEB_DIR = os.path.join(os.path.dirname(__file__), "web")
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}


def editor_command(path: str, line: int):
    """Kept for older callers: (argv, name)."""
    argv, name, _pats, _term = system.editor_command(path, line)
    return argv, name


class LayoutCache:
    def __init__(self, size=48):
        self.size = size
        self.data: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key, make):
        with self.lock:
            if key in self.data:
                self.data.move_to_end(key)
                return self.data[key]
        value = make()
        with self.lock:
            self.data[key] = value
            while len(self.data) > self.size:
                self.data.popitem(last=False)
        return value


class Hooks:
    """Lets the desktop app take over things a browser page cannot do well."""

    desktop = False

    def activation_token(self) -> str | None:
        return None


def _graph_opts(q):
    kinds = tuple(sorted(k for k in q.get("kinds", "").split(",") if k)) if "kinds" in q else None
    opts = dict(
        kinds=list(kinds) if kinds is not None else None,
        show_libs=q.get("libs", "1") == "1",
        show_enums=q.get("enums", "1") == "1",
        show_isolated=q.get("isolated", "1") == "1",
        focus=q.get("focus") or None,
        depth=max(1, min(9, int(q.get("depth", "1") or 1))),
        direction=q.get("dir", "both") if q.get("dir") in ("both", "in", "out") else "both",
        hidden_groups=tuple(sorted(x for x in q.get("hidden", "").split("\x01") if x)),
    )
    key = (kinds, tuple(sorted((k, v) for k, v in opts.items() if k != "kinds")))
    return opts, key


class Remote:
    """This window's entry in the live registry (what the user selected), and the commands Claude sends it."""

    def __init__(self, project: Project, kind: str):
        from . import live

        self.session = live.LiveSession(project.root, kind, project.model.name if project.model else "")
        self.cmds = []  # (seq, command)
        self.seq = 0
        self.cond = threading.Condition()
        self.closed = False
        threading.Thread(target=self._poll, daemon=True).start()

    def _poll(self):
        while not self.closed:
            for c in self.session.take_commands():
                with self.cond:
                    self.seq += 1
                    self.cmds.append((self.seq, c))
                    del self.cmds[:-20]
                    self.cond.notify_all()
            time.sleep(0.25)

    def push(self, c):
        """Hand a command to the page directly (from the built-in Claude chat)."""
        with self.cond:
            self.seq += 1
            self.cmds.append((self.seq, c))
            del self.cmds[:-20]
            self.cond.notify_all()

    def close(self):
        self.closed = True
        self.session.close()


class AppHost:
    """Lets the built-in Claude chat see and change what this window shows."""

    def __init__(self, remote: Remote | None):
        self.remote = remote
        self.kind = remote.session.data.get("kind", "app") if remote else "browser"
        self.last = {}

    def selection(self) -> dict:
        d = self.remote.session.data if self.remote else {}
        return {"view": d.get("view") or self.last.get("view"), "selected": d.get("selected"), "focus": d.get("focus")}

    def show(self, nid, view, focus) -> bool:
        if not self.remote:
            return False
        self.remote.push({"action": "focus" if focus else "select", "id": nid, "view": view, "from": "chat"})
        return True


_viewers_lock = threading.Lock()


def _peer_closed(sock) -> bool:
    """True once the browser has closed an event stream (it never sends anything on it)."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def exit_when_closed(httpd, first_grace=120.0, grace=20.0):
    """Stop the server once no window has been connected for a while (app launched without a console)."""
    started = time.time()

    def watch():
        while not httpd.stopping:
            time.sleep(2)
            with _viewers_lock:
                n = getattr(httpd, "viewers", 0)
                seen = getattr(httpd, "viewer_seen", None)
            if n:
                continue
            if (seen is None and time.time() - started > first_grace) or (seen and time.time() - seen > grace):
                httpd.stopping = True
                httpd.shutdown()
                return

    threading.Thread(target=watch, daemon=True, name="exit-when-closed").start()


def make_handler(project: Project, token: str, hooks: Hooks | None = None, remote: Remote | None = None):
    hooks = hooks or Hooks()
    cache = LayoutCache()
    with open(os.path.join(WEB_DIR, "index.html"), encoding="utf-8") as fh:
        index_html = fh.read().replace("{{TOKEN}}", token).replace("{{DESKTOP}}", "true" if hooks.desktop else "false")
    static = {f for f in os.listdir(WEB_DIR) if os.path.splitext(f)[1] in CONTENT_TYPES and f != "index.html"}
    chat_box = {}
    chat_lock = threading.Lock()

    def get_chat():
        from . import assistant

        with chat_lock:
            if "chat" not in chat_box:
                chat_box["chat"] = assistant.Chat(project, AppHost(remote))
            return chat_box["chat"]

    def project_file(rel):
        root = os.path.realpath(project.root)
        full = os.path.realpath(os.path.join(root, str(rel or "")))
        if not full.startswith(root + os.sep) or not os.path.exists(full):
            return None
        return full

    def find_file(rel):
        """A path Claude wrote may be shortened (Scene.h, ecs/Scene.h): find the project file it means."""
        rel = str(rel or "").strip().lstrip("./")
        if not rel or ".." in rel.split("/"):
            return None
        hits = sorted({n.path for n in project.model.nodes.values()
                       if n.path and (n.path == rel or n.path.endswith("/" + rel))}, key=len)
        return project_file(hits[0]) if hits else None

    def prefer_words():
        m = project.model
        words = {os.path.basename(m.root), m.name}
        for nid in m.view_nodes.get("modules", [])[:40]:
            n = m.nodes.get(nid)
            if n and n.kind == "module":
                words.add(n.label)
        return [w for w in words if w and len(w) > 2]

    class Handler(BaseHTTPRequestHandler):
        server_version = "cppgraph"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet
            pass

        # -- helpers ------------------------------------------------------
        def send_bytes(self, data: bytes, ctype: str, status=200, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def send_json(self, obj, status=200):
            self.send_bytes(json.dumps(obj, separators=(",", ":")).encode(), "application/json", status)

        def bad(self, msg, status=400):
            self.send_json({"error": msg}, status)

        # -- GET ------------------------------------------------------------
        def do_GET(self):
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _get(self):
            url = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            path = url.path
            if path in ("/", "/index.html"):
                return self.send_bytes(index_html.encode(), CONTENT_TYPES[".html"])
            if path[1:] in static:
                with open(os.path.join(WEB_DIR, path[1:]), "rb") as fh:
                    return self.send_bytes(fh.read(), CONTENT_TYPES[os.path.splitext(path)[1]])
            model = project.model
            if path == "/api/meta":
                return self.send_json({"meta": graph.meta_json(), "summary": graph.summary_json(model),
                                       "desktop": hooks.desktop, "editor": _editor_info(),
                                       "prefs": system.ui_prefs(project.root)})
            if path == "/api/graph":
                view = q.get("view", "files")
                opts, key = _graph_opts(q)
                result = cache.get(("g", model.version, view, key), lambda: graph.web_layout(model, view, **opts))
                return self.send_json(result)
            if path == "/api/term":
                from .termrender import TermGraph, term_json

                view = q.get("view", "files")
                opts, key = _graph_opts(q)

                def make():
                    tg = TermGraph(model, view, **{k: v for k, v in opts.items()})
                    d = term_json(tg, changed=model.changed)
                    d["version"] = model.version
                    d["view"] = view
                    return d

                return self.send_json(cache.get(("t", model.version, view, key), make))
            if path == "/api/node":
                d = graph.describe(model, q.get("id", ""), q.get("view") or None)
                return self.send_json(d) if d else self.bad("unknown node", 404)
            if path == "/api/search":
                return self.send_json(graph.search(model, q.get("q", "")))
            if path == "/api/insights":
                return self.send_json(graph.insights_json(model))
            if path == "/api/snippet":
                try:
                    line = int(q.get("line", "1"))
                except ValueError:
                    line = 1
                sn = graph.read_snippet(model, q.get("path", ""), line)
                return self.send_json(sn) if sn else self.bad("no such file", 404)
            if path == "/api/events":
                return self._events(q)
            if path.startswith("/api/assistant/"):
                if not secrets.compare_digest(self.headers.get("X-Cppgraph-Token", "") or q.get("t", ""), token):
                    return self.bad("forbidden", 403)
                from . import assistant

                if path == "/api/assistant/state":
                    return self.send_json(get_chat().state())
                if path == "/api/assistant/usage":
                    return self.send_json(assistant.usage_summary(detail=True))
                if path == "/api/assistant/events":
                    return self._chat_events(q)
            if path == "/api/context":
                from .claude import format_node

                nid = q.get("id", "")
                if nid not in model.nodes:
                    return self.bad("unknown node", 404)
                body = format_node(model, nid, q.get("view") or None).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            self.bad("not found", 404)

        def _events(self, q):
            srv = self.server
            with _viewers_lock:
                srv.viewers = getattr(srv, "viewers", 0) + 1
                srv.viewer_seen = time.time()
            try:
                self._event_loop(q)
            finally:
                with _viewers_lock:
                    srv.viewers -= 1
                    srv.viewer_seen = time.time()

        def _event_loop(self, q):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            version = -1
            last_sent = 0.0
            last_cmd = remote.seq if remote else 0
            while not getattr(self.server, "stopping", False):
                if remote:
                    with remote.cond:
                        todo = [c for s, c in remote.cmds if s > last_cmd]
                        last_cmd = remote.seq
                    for c in todo:
                        self.wfile.write(f"data: {json.dumps({'command': c})}\n\n".encode())
                        self.wfile.flush()
                        last_sent = time.time()
                model = project.model
                if model.version != version:
                    version = model.version
                    names = [os.path.basename(p) for p in model.changed_files]
                    payload = {"version": version, "changed": names, "error": project.last_error and project.last_error[-600:]}
                    self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                    self.wfile.flush()
                    last_sent = time.time()
                if _peer_closed(self.connection):
                    return
                if time.time() - last_sent > 15:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_sent = time.time()
                project.wait_for_change(version, 0.3)

        def _chat_events(self, q):
            chat = get_chat()
            try:
                seq = int(q.get("since", "0"))
            except ValueError:
                seq = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            while not getattr(self.server, "stopping", False):
                evs = chat.events_since(seq, 15.0)
                if evs is None:
                    self.wfile.write(b'data: {"t":"resync"}\n\n')
                    seq = chat.seq
                elif not evs:
                    self.wfile.write(b": ping\n\n")
                else:
                    buf = []
                    for e in evs:
                        buf.append(f"data: {json.dumps(e, separators=(',', ':'))}\n\n")
                        seq = e["seq"]
                    self.wfile.write("".join(buf).encode())
                self.wfile.flush()

        def _assistant_post(self, path, body):
            from . import assistant

            if path == "/api/assistant/send":
                sel = {k: body.get(k) for k in ("view", "selected", "focus")}
                return self.send_json(get_chat().send(str(body.get("text") or ""), sel))
            if path == "/api/assistant/stop":
                get_chat().stop()
                return self.send_json({"ok": True})
            if path == "/api/assistant/new":
                get_chat().reset()
                return self.send_json({"ok": True})
            if path == "/api/assistant/settings":
                cfg = assistant.update_config(body.get("settings") or {})
                return self.send_json({"ok": True, "config": cfg, "usage": assistant.usage_summary(),
                                       "worst_case": assistant.worst_case(cfg)})
            if path == "/api/assistant/key":
                if body.get("remove"):
                    return self.send_json(assistant.remove_key())
                r = assistant.save_key(str(body.get("key") or ""))
                if r.get("ok") and assistant.sdk_available():
                    r["test"] = assistant.test_key()
                return self.send_json(r)
            if path == "/api/assistant/test":
                return self.send_json(assistant.test_key(body.get("model")))
            if path == "/api/assistant/usage/reset":
                assistant.reset_usage()
                return self.send_json({"ok": True, "usage": assistant.usage_summary(detail=True)})
            return self.bad("not found", 404)

        # -- POST -------------------------------------------------------------
        def do_POST(self):
            try:
                self._post()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _post(self):
            if not secrets.compare_digest(self.headers.get("X-Cppgraph-Token", ""), token):
                return self.bad("forbidden", 403)
            n = int(self.headers.get("Content-Length", "0") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self.bad("bad json")
            path = urlparse(self.path).path
            if path.startswith("/api/assistant/"):
                return self._assistant_post(path, body)
            if path == "/api/refresh":
                threading.Thread(target=project.refresh, kwargs={"force": True}, daemon=True).start()
                return self.send_json({"ok": True})
            if path == "/api/open":
                full = project_file(body.get("path")) or find_file(body.get("path"))
                if not full or not os.path.isfile(full):
                    return self.send_json({"ok": False, "error": "file is outside the project"})
                try:
                    line = int(body.get("line") or 1)
                except (TypeError, ValueError):
                    line = 1
                return self.send_json(system.open_in_editor(full, line, prefer=prefer_words(), token=hooks.activation_token()))
            if path == "/api/reveal":
                full = project_file(body.get("path")) or os.path.realpath(project.root)
                ok = system.reveal(full, token=hooks.activation_token())
                return self.send_json({"ok": ok})
            if path == "/api/terminal":
                view = body.get("view") if body.get("view") in graph.VIEWS else None
                focus = body.get("focus") if body.get("focus") in project.model.nodes else None
                try:
                    name = system.open_tui(project.root, view, focus, token=hooks.activation_token())
                except OSError as exc:
                    return self.send_json({"ok": False, "error": str(exc)})
                return self.send_json({"ok": True, "terminal": name})
            if path == "/api/state":
                if remote:
                    remote.session.update(view=body.get("view"), selected=body.get("selected"),
                                          focus=body.get("focus"), name=project.model.name)
                return self.send_json({"ok": True})
            if path == "/api/prefs":
                prefs = body.get("prefs")
                system.save_ui_prefs(project.root, prefs if isinstance(prefs, dict) else None, body.get("theme"),
                                     body.get("panels"), body.get("chat"))
                return self.send_json({"ok": True})
            if path == "/api/editor":
                choice = body.get("editor")
                if choice == "custom":
                    cmd = str(body.get("cmd") or "").strip()
                    if not cmd:
                        return self.send_json({"ok": False, "error": "empty command"})
                    system.update_settings(editor="custom", editor_cmd=cmd)
                elif choice == "auto" or any(e["id"] == choice for e in system.available_editors()):
                    system.update_settings(editor=choice)
                else:
                    return self.send_json({"ok": False, "error": "unknown editor"})
                return self.send_json({"ok": True, "editor": _editor_info()})
            self.bad("not found", 404)

    return Handler


def _editor_info():
    s = system.settings()
    argv, name, _p, _t = system.editor_command("{file}", 1)
    return {"choice": system.editor_choice(), "custom": s.get("editor_cmd", ""), "resolved": name,
            "available": system.available_editors()}


def _chromium_browsers() -> list[tuple[str, str]]:
    """(name, executable) of Chromium-based browsers that can open an --app window, default browser first."""
    found = []
    if system.IS_WIN:
        roots = [os.environ.get(v, "") for v in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        rel = [("edge", "Microsoft\\Edge\\Application\\msedge.exe"), ("chrome", "Google\\Chrome\\Application\\chrome.exe"),
               ("brave", "BraveSoftware\\Brave-Browser\\Application\\brave.exe"), ("vivaldi", "Vivaldi\\Application\\vivaldi.exe")]
        for name, r in rel:
            for root in roots:
                p = os.path.join(root, r) if root else ""
                if p and os.path.isfile(p):
                    found.append((name, p))
                    break
        return found
    if system.IS_MAC:
        apps = [("chrome", "Google Chrome.app/Contents/MacOS/Google Chrome"), ("edge", "Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                ("brave", "Brave Browser.app/Contents/MacOS/Brave Browser"), ("chromium", "Chromium.app/Contents/MacOS/Chromium"),
                ("vivaldi", "Vivaldi.app/Contents/MacOS/Vivaldi"), ("arc", "Arc.app/Contents/MacOS/Arc")]
        for name, r in apps:
            for root in ("/Applications", os.path.expanduser("~/Applications")):
                p = os.path.join(root, r)
                if os.path.isfile(p):
                    found.append((name, p))
                    break
        return found
    try:
        default = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True,
                                 timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        default = ""
    names = ["chromium", "chromium-browser", "google-chrome-stable", "google-chrome", "brave", "brave-browser",
             "microsoft-edge-stable", "microsoft-edge", "vivaldi-stable", "thorium-browser"]
    names.sort(key=lambda n: not (default and default.split(".")[0].startswith(n.split("-")[0])))
    for n in names:
        exe = shutil.which(n)
        if exe:
            found.append((n, exe))
    if not found:  # Flatpak installs
        for app, name in (("com.google.Chrome", "chrome"), ("org.chromium.Chromium", "chromium"),
                          ("com.brave.Browser", "brave"), ("com.microsoft.Edge", "edge")):
            for base in ("/var/lib/flatpak/exports/bin", os.path.expanduser("~/.local/share/flatpak/exports/bin")):
                p = os.path.join(base, app)
                if os.path.isfile(p):
                    found.append((name, p))
    return found


def open_app_window(url: str) -> str:
    """Open url as a chromeless browser app window, or in the default browser."""
    for name, exe in _chromium_browsers():
        try:
            system._spawn([exe, f"--app={url}", "--new-window"])
            return f"{name} app window"
        except OSError:
            continue
    webbrowser.open(url)
    return "default browser"


def make_server(project: Project, host="127.0.0.1", port=0, hooks: Hooks | None = None, tries=30):
    token = secrets.token_urlsafe(18)
    hooks = hooks or Hooks()
    remote = Remote(project, "app" if hooks.desktop else "browser")
    handler = make_handler(project, token, hooks, remote)
    httpd = None
    last_exc = None
    for p in ([0] if port == 0 else range(port, port + tries)):
        try:
            httpd = ThreadingHTTPServer((host, p), handler)
            break
        except OSError as exc:
            last_exc = exc
    if httpd is None:
        raise SystemExit(f"cppgraph: could not bind a port near {port}: {last_exc}")
    httpd.daemon_threads = True
    httpd.stopping = False
    httpd.remote = remote
    close = httpd.server_close

    def server_close():
        remote.close()
        close()

    httpd.server_close = server_close
    return httpd, f"http://{host}:{httpd.server_address[1]}/"


def serve(project: Project, host="127.0.0.1", port=8765, open_window=True, app_mode=True):
    httpd, url = make_server(project, host, port)
    how = None
    if open_window:
        how = open_app_window(url) if app_mode else (webbrowser.open(url) and "browser")
    return httpd, url, how
