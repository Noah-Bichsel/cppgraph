"""The desktop app: a native GTK window that hosts the graph UI in WebKit.

One process serves every window (a second `cppgraph` call just opens a window
in the running app). Each window owns a session: the parsed project, the file
watcher, and a private HTTP server on 127.0.0.1 that only this window talks to.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import traceback
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
try:
    gi.require_version("WebKit2", "4.1")
except ValueError:
    gi.require_version("WebKit2", "4.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, WebKit2  # noqa: E402

from . import __version__, graph, system  # noqa: E402
from .project import Project, Watcher  # noqa: E402
from .server import WEB_DIR, Hooks, make_server  # noqa: E402

APP_ID = "dev.cppgraph.App"
ICON_FILE = os.path.join(WEB_DIR, "icon.svg")
BG = Gdk.RGBA()
BG.parse("#0b0e14")
PROJECT_MARKERS = ("CMakeLists.txt", "meson.build", "compile_commands.json", "Makefile", "premake5.lua", "xmake.lua", ".git")


def project_root_for(path: str) -> str:
    """A dropped or chosen file opens the project it belongs to."""
    path = os.path.realpath(path)
    if os.path.isdir(path):
        return path
    d = os.path.dirname(path)
    best = d
    while True:
        if any(os.path.exists(os.path.join(d, m)) for m in PROJECT_MARKERS):
            best = d
            if os.path.exists(os.path.join(d, ".git")):
                break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return best


class DesktopHooks(Hooks):
    desktop = True

    def activation_token(self):
        """Ask the compositor for an xdg-activation token (on the GTK thread)."""
        box = {}
        done = threading.Event()

        def get():
            try:
                ctx = Gdk.Display.get_default().get_app_launch_context()
                ctx.set_timestamp(Gtk.get_current_event_time())
                info = Gio.AppInfo.create_from_commandline("true", "cppgraph", Gio.AppInfoCreateFlags.SUPPORTS_STARTUP_NOTIFICATION)
                box["token"] = ctx.get_startup_notify_id(info, [])
            except Exception:  # noqa: BLE001 - best effort only
                box["token"] = None
            done.set()
            return False

        GLib.idle_add(get)
        done.wait(1.5)
        return box.get("token")


class Session:
    def __init__(self, root: str, options: dict):
        self.root = os.path.realpath(root)
        self.options = options
        self.project = None
        self.watcher = None
        self.httpd = None
        self.url = None

    def start(self):
        o = self.options
        self.project = Project(self.root, build_dir=o.get("build_dir"), exclude=o.get("exclude") or [],
                               include_vendor=o.get("include_vendor", False))
        self.project.refresh()
        self.watcher = Watcher(self.project)
        self.watcher.start()
        self.httpd, self.url = make_server(self.project, hooks=DesktopHooks())
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True).start()

    def stop(self):
        if self.watcher:
            self.watcher.stop()
        if self.httpd:
            self.httpd.stopping = True
            threading.Thread(target=lambda h=self.httpd: (h.shutdown(), h.server_close()), daemon=True).start()
        self.watcher = self.httpd = None


# ---------------------------------------------------------------------- window


class AppWindow(Gtk.ApplicationWindow):
    def __init__(self, app: "App"):
        super().__init__(application=app, title="cppgraph")
        self.app = app
        self.session: Session | None = None
        self.loading_root = None
        self.page_ready = False
        self.state = {}
        self._restore_geometry()
        self.set_icon_name(APP_ID)

        ucm = WebKit2.UserContentManager()
        ucm.register_script_message_handler("cppgraph")
        ucm.connect("script-message-received::cppgraph", self._on_message)
        self.webview = WebKit2.WebView.new_with_user_content_manager(ucm)
        self.webview.set_background_color(BG)
        st = self.webview.get_settings()
        st.set_enable_developer_extras(bool(os.environ.get("CPPGRAPH_DEVTOOLS")))
        st.set_enable_back_forward_navigation_gestures(False)
        st.set_javascript_can_access_clipboard(True)
        for name in ("set_enable_smooth_scrolling",):
            if hasattr(st, name):
                getattr(st, name)(True)
        self.webview.connect("decide-policy", self._on_policy)
        self.webview.connect("context-menu", self._on_context_menu)
        self.webview.connect("load-failed", self._on_load_failed)
        if os.environ.get("CPPGRAPH_TEST_SNAPSHOT"):
            self.webview.connect("load-changed", self._test_loaded)
        self.add(self.webview)
        self._install_actions()
        self.connect("destroy", self._on_destroy)
        self.connect("configure-event", self._remember_geometry)
        self.connect("window-state-event", self._remember_geometry)
        self.webview.show()

    # -- geometry ------------------------------------------------------------
    def _restore_geometry(self):
        g = system.settings().get("window") or {}
        w, h = g.get("w", 1480), g.get("h", 900)
        self.set_default_size(max(900, w), max(600, h))
        if g.get("max"):
            self.maximize()

    _geo_timer = 0

    def _remember_geometry(self, *_):
        if self._geo_timer:
            GLib.source_remove(self._geo_timer)

        def save():
            self._geo_timer = 0
            gdk = self.get_window()
            maxed = bool(gdk and gdk.get_state() & Gdk.WindowState.MAXIMIZED)
            w, h = self.get_size()
            prev = system.settings().get("window") or {}
            system.update_settings(window={"w": prev.get("w", w) if maxed else w, "h": prev.get("h", h) if maxed else h, "max": maxed})
            return False

        self._geo_timer = GLib.timeout_add(600, save)
        return False

    # -- pages ---------------------------------------------------------------
    def show_welcome(self, error: str | None = None):
        self._close_session()
        self.page_ready = False
        argv, name, _p, _t = system.editor_command("x", 1)
        data = {"mode": "welcome", "recent": system.recent_projects()[:9], "editor": name, "error": error}
        self._load_template(data)
        self.set_title("cppgraph")
        self._set_project_actions(False)

    def _load_template(self, data):
        with open(os.path.join(WEB_DIR, "welcome.html"), encoding="utf-8") as fh:
            html = fh.read().replace("__DATA__", json.dumps(data).replace("</", "<\\/"))
        self.webview.load_html(html, "file://" + WEB_DIR + "/")

    def open_project(self, root: str):
        root = project_root_for(root)
        if not os.path.isdir(root):
            self.show_welcome(f"{root} is not a folder")
            return
        self._close_session()
        self.loading_root = root
        self._load_template({"mode": "loading", "name": os.path.basename(root), "path": root})
        self.set_title(f"{os.path.basename(root)} — cppgraph")
        self._set_project_actions(False)
        session = Session(root, self.app.options)

        def work():
            try:
                session.start()
                err = None
            except Exception:  # noqa: BLE001
                err = traceback.format_exc(limit=4)
            GLib.idle_add(self._session_ready, session, err)

        threading.Thread(target=work, daemon=True).start()

    def _session_ready(self, session: Session, err):
        if self.loading_root != session.root:  # the user opened something else meanwhile
            session.stop()
            return False
        self.loading_root = None
        if err:
            session.stop()
            self.show_welcome(f"Could not open {session.root}:\n{err}")
            return False
        self.session = session
        m = session.project.model
        system.add_recent(session.root, m.name, m.stats)
        self.app.rebuild_recent()
        self.set_title(f"{m.name} — cppgraph")
        self.webview.load_uri(session.url)
        self._set_project_actions(True)
        return False

    def _close_session(self):
        if self.session:
            self.session.stop()
            self.session = None
        self.loading_root = None

    def _on_destroy(self, *_):
        self._close_session()

    def _on_load_failed(self, wv, event, uri, error):
        if self.session and uri.startswith(self.session.url):
            GLib.timeout_add(400, lambda: (self.webview.load_uri(self.session.url) if self.session else None) and False)
        return False

    # -- test hook: CPPGRAPH_TEST_SNAPSHOT=/path/prefix, CPPGRAPH_TEST_STEPS="js;;js" ----------
    _test_started = False

    def _test_loaded(self, wv, event):
        if event != WebKit2.LoadEvent.FINISHED or self._test_started:
            return
        if self.loading_root:  # the scanning page; wait for the real one
            if os.environ.get("CPPGRAPH_TEST_SNAP_LOADING"):
                GLib.timeout_add(300, lambda: self._snap(os.environ["CPPGRAPH_TEST_SNAPSHOT"] + "-loading.png", None) or False)
            return
        self._test_started = True
        steps = [""] + [x for x in os.environ.get("CPPGRAPH_TEST_STEPS", "").split(";;") if x.strip()]
        prefix = os.environ["CPPGRAPH_TEST_SNAPSHOT"]

        def run(i):
            if i >= len(steps):
                GLib.timeout_add(300, lambda: self.app.quit() or False)
                return False
            if steps[i].startswith("@"):  # an action name, e.g. @win.view::types
                name = steps[i][1:]
                group, _, rest = name.partition(".")
                act, _, target = rest.partition("::")
                tgt = GLib.Variant.new_string(target) if target else None
                (self if group == "win" else self.app).activate_action(act, tgt)
            elif steps[i]:
                self.js(steps[i])
            GLib.timeout_add(1400, lambda: self._snap(f"{prefix}-{i}.png", lambda: run(i + 1)) or False)
            return False

        GLib.timeout_add(1800, lambda: run(0))

    def _snap(self, path, then):
        def done(wv, res):
            try:
                surf = wv.get_snapshot_finish(res)
                surf.write_to_png(path)
                print("snapshot", path, flush=True)
            except Exception as exc:  # noqa: BLE001
                print("snapshot failed", exc, flush=True)
            if then:
                then()

        self.webview.get_snapshot(WebKit2.SnapshotRegion.VISIBLE, WebKit2.SnapshotOptions.NONE, None, done)

    # -- web view hooks ----------------------------------------------------------
    def _allowed(self, uri: str) -> bool:
        if uri.startswith("about:") or uri.startswith("file://" + WEB_DIR):
            return True
        return bool(self.session and uri.startswith(self.session.url))

    def _on_policy(self, wv, decision, dtype):
        if dtype not in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            return False
        uri = decision.get_navigation_action().get_request().get_uri()
        if dtype == WebKit2.PolicyDecisionType.NAVIGATION_ACTION and self._allowed(uri):
            return False
        decision.ignore()
        if uri.startswith("file://"):
            path = unquote(urlparse(uri).path)
            if os.path.exists(path):
                GLib.idle_add(lambda: self.open_project(path) or False)
        elif uri.startswith(("http://", "https://")) and not self._allowed(uri):
            Gtk.show_uri_on_window(self, uri, Gtk.get_current_event_time())
        return True

    def _on_context_menu(self, wv, menu, event, hit):
        # The page has its own menus. Keep the native one only for text fields.
        return not hit.context_is_editable()

    def _on_message(self, ucm, result):
        try:
            value = result.get_js_value() if hasattr(result, "get_js_value") else result
            msg = json.loads(value.to_string())
        except (ValueError, AttributeError):
            return
        t = msg.get("type")
        if t == "state":
            self.state = msg
            self._sync_state()
        elif t == "ready":
            self.page_ready = True
        elif t == "copy":
            Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(str(msg.get("text", "")), -1)
        elif t == "open-dialog":
            self.app.activate_action("open-project", None)
        elif t == "open":
            self.open_project(str(msg.get("path", "")))
        elif t == "remove-recent":
            system.remove_recent(str(msg.get("path", "")))
            self.app.rebuild_recent()
            self.show_welcome()
        elif t == "tui-recent":
            rec = [r for r in system.recent_projects() if r.get("exists")]
            if rec:
                try:
                    system.open_tui(rec[0]["path"], token=DesktopHooks().activation_token())
                except OSError as exc:
                    self.show_welcome(str(exc))
            else:
                self.app.activate_action("open-project", None)

    def js(self, code: str):
        if hasattr(self.webview, "evaluate_javascript"):
            self.webview.evaluate_javascript(code, -1, None, None, None, None, None)
        else:
            self.webview.run_javascript(code, None, None, None)

    def command(self, name, arg=None):
        if not self.session:
            return
        self.js(f"window.cppgraph && window.cppgraph.command({json.dumps(name)}, {json.dumps(arg)})")

    # -- actions -------------------------------------------------------------------
    PROJECT_ACTIONS = ("view", "term-style", "dark-theme", "search", "fit", "zoom-in", "zoom-out", "back", "forward",
                       "open-editor", "copy-path", "reveal", "terminal", "rescan", "next-insight", "shortcuts",
                       "choose-editor", "close-project", "focus", "exit-focus", "libs", "claude", "claude-settings",
                       "claude-usage", "claude-new", "ask")

    def _install_actions(self):
        def simple(name, cb):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: cb())
            self.add_action(a)

        view = Gio.SimpleAction.new_stateful("view", GLib.VariantType.new("s"), GLib.Variant.new_string("files"))
        view.connect("change-state", self._on_view)
        self.add_action(view)
        term = Gio.SimpleAction.new_stateful("term-style", None, GLib.Variant.new_boolean(False))
        term.connect("change-state", lambda a, v: (a.set_state(v), self.command("style", "term" if v.get_boolean() else "graph")))
        self.add_action(term)
        dark = Gio.SimpleAction.new_stateful("dark-theme", None, GLib.Variant.new_boolean(True))
        dark.connect("change-state", lambda a, v: (a.set_state(v), self.command("theme")))
        self.add_action(dark)
        chat = Gio.SimpleAction.new_stateful("claude", None, GLib.Variant.new_boolean(False))
        chat.connect("change-state", lambda a, v: (a.set_state(v), self.command("claude")))
        self.add_action(chat)
        full = Gio.SimpleAction.new_stateful("fullscreen", None, GLib.Variant.new_boolean(False))
        full.connect("change-state", self._on_fullscreen)
        self.add_action(full)
        for name in ("search", "fit", "zoom-in", "zoom-out", "back", "forward", "open-editor", "copy-path", "reveal",
                     "terminal", "rescan", "next-insight", "shortcuts", "choose-editor", "focus", "exit-focus", "libs",
                     "claude-settings", "claude-usage", "claude-new", "ask"):
            simple(name, lambda n=name: self.command(n))
        simple("close-project", self.show_welcome)
        simple("close", self.close)

    def _on_view(self, action, value):
        action.set_state(value)
        self.command("view", value.get_string())

    def _on_fullscreen(self, action, value):
        action.set_state(value)
        (self.fullscreen if value.get_boolean() else self.unfullscreen)()

    def _set_project_actions(self, on: bool):
        for name in self.PROJECT_ACTIONS:
            a = self.lookup_action(name)
            if a:
                a.set_enabled(on)
        if on:
            self._sync_state()

    def _sync_state(self):
        st = self.state
        if not self.session:
            return
        if st.get("view"):
            self.lookup_action("view").set_state(GLib.Variant.new_string(st["view"]))
        self.lookup_action("term-style").set_state(GLib.Variant.new_boolean(st.get("style") == "term"))
        self.lookup_action("dark-theme").set_state(GLib.Variant.new_boolean(st.get("theme", "dark") == "dark"))
        self.lookup_action("claude").set_state(GLib.Variant.new_boolean(bool(st.get("chat"))))
        has_path = bool(st.get("hasPath"))
        for name, on in (("open-editor", has_path), ("copy-path", bool(st.get("selected"))), ("reveal", True),
                         ("focus", bool(st.get("selected"))), ("exit-focus", bool(st.get("focus"))),
                         ("back", bool(st.get("back"))), ("forward", bool(st.get("fwd")))):
            self.lookup_action(name).set_enabled(on)
        if st.get("title"):
            self.set_title(f"{st['title']} — cppgraph")


# ---------------------------------------------------------------------- application

MENU = [
    ("_File", [
        [("New Window", "app.new-window"), ("Open Project…", "app.open-project"), ("Open Recent", "@recent")],
        [("Open Terminal Version", "win.terminal")],
        [("Close Project", "win.close-project"), ("Close Window", "win.close"), ("Quit", "app.quit")],
    ]),
    ("_View", [
        [("Modules", "win.view::modules"), ("Files", "win.view::files"), ("Types", "win.view::types")],
        [("Terminal Look", "win.term-style"), ("Dark Theme", "win.dark-theme"), ("Show Libraries", "win.libs")],
        [("Zoom In", "win.zoom-in"), ("Zoom Out", "win.zoom-out"), ("Fit to Window", "win.fit"), ("Full Screen", "win.fullscreen")],
    ]),
    ("_Go", [
        [("Search…", "win.search"), ("Back", "win.back"), ("Forward", "win.forward")],
        [("Focus on Selection", "win.focus"), ("Leave Focus", "win.exit-focus")],
        [("Next Insight", "win.next-insight")],
    ]),
    ("_Node", [
        [("Open in Editor", "win.open-editor"), ("Copy Path", "win.copy-path"), ("Show in File Manager", "win.reveal")],
    ]),
    ("_Claude", [
        [("Claude Panel", "win.claude"), ("Ask About Selection", "win.ask"), ("New Chat", "win.claude-new")],
        [("Settings and Limits…", "win.claude-settings"), ("Usage…", "win.claude-usage")],
    ]),
    ("_Tools", [
        [("Rescan Project", "win.rescan"), ("Choose Editor…", "win.choose-editor")],
    ]),
    ("_Help", [
        [("Keyboard Shortcuts", "win.shortcuts"), ("About cppgraph", "app.about")],
    ]),
]

ACCELS = {
    "app.new-window": ["<Primary><Shift>n"],
    "app.open-project": ["<Primary>o"],
    "app.quit": ["<Primary>q"],
    "win.close": ["<Primary>w"],
    "win.close-project": ["<Primary><Shift>w"],
    "win.view::modules": ["<Primary>1"],
    "win.view::files": ["<Primary>2"],
    "win.view::types": ["<Primary>3"],
    "win.term-style": ["<Primary>t"],
    "win.terminal": ["<Primary><Shift>t"],
    "win.search": ["<Primary>f", "<Primary>k", "<Primary>p"],
    "win.fit": ["<Primary>0"],
    "win.zoom-in": ["<Primary>plus", "<Primary>equal", "<Primary>KP_Add"],
    "win.zoom-out": ["<Primary>minus", "<Primary>KP_Subtract"],
    "win.back": ["<Alt>Left"],
    "win.forward": ["<Alt>Right"],
    "win.open-editor": ["<Primary>e"],
    "win.copy-path": ["<Primary><Shift>c"],
    "win.rescan": ["F5", "<Primary>r"],
    "win.next-insight": ["<Primary>i"],
    "win.shortcuts": ["F1", "<Primary>question", "<Primary>slash"],
    "win.choose-editor": ["<Primary>comma"],
    "win.fullscreen": ["F11"],
    "win.claude": ["<Primary>l"],
    "win.claude-settings": ["<Primary><Shift>l"],
}


class App(Gtk.Application):
    def __init__(self, options: dict, unique=True):
        flags = Gio.ApplicationFlags.HANDLES_OPEN
        if not unique:
            flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=APP_ID, flags=flags)
        self.options = options
        self.recent_menu = Gio.Menu()

    # -- setup -----------------------------------------------------------------------
    def do_startup(self):
        Gtk.Application.do_startup(self)
        GLib.set_application_name("cppgraph")
        Gtk.Window.set_default_icon_name(APP_ID)
        if not Gtk.IconTheme.get_default().has_icon(APP_ID):
            try:
                Gtk.Window.set_default_icon(GdkPixbuf.Pixbuf.new_from_file_at_size(ICON_FILE, 128, 128))
            except GLib.Error:
                pass
        for name, cb in (("new-window", self._new_window), ("open-project", self._open_dialog),
                         ("quit", self._quit), ("about", self._about)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_a, f=cb: f())
            self.add_action(a)
        rec = Gio.SimpleAction.new("open-recent", GLib.VariantType.new("s"))
        rec.connect("activate", lambda a, v: self._open_in_window(v.get_string()))
        self.add_action(rec)
        for action, keys in ACCELS.items():
            self.set_accels_for_action(action, keys)
        self.set_menubar(self._build_menu())
        self.rebuild_recent()

    def _build_menu(self):
        bar = Gio.Menu()
        for title, sections in MENU:
            menu = Gio.Menu()
            for sec in sections:
                section = Gio.Menu()
                for label, action in sec:
                    if action == "@recent":
                        section.append_submenu(label, self.recent_menu)
                    else:
                        section.append(label, action)
                menu.append_section(None, section)
            bar.append_submenu(title, menu)
        return bar

    def rebuild_recent(self):
        self.recent_menu.remove_all()
        items = [r for r in system.recent_projects() if r.get("exists")][:10]
        for r in items:
            item = Gio.MenuItem.new(f"{r['name']}  —  {r['path']}", None)
            item.set_action_and_target_value("app.open-recent", GLib.Variant.new_string(r["path"]))
            self.recent_menu.append_item(item)
        if not items:
            self.recent_menu.append("No recent projects", "app.none")

    # -- windows ----------------------------------------------------------------------
    def _window_for_new_project(self) -> AppWindow:
        win = self.get_active_window()
        if isinstance(win, AppWindow) and not win.session and not win.loading_root:
            return win
        for w in self.get_windows():
            if isinstance(w, AppWindow) and not w.session and not w.loading_root:
                return w
        if isinstance(win, AppWindow) and self.options.get("reuse_window"):
            return win
        return AppWindow(self)

    def _open_in_window(self, path, new=False):
        win = AppWindow(self) if new else self._window_for_new_project()
        win.show_all()
        win.open_project(path)
        win.present()

    def _new_window(self):
        win = AppWindow(self)
        win.show_all()
        win.show_welcome()
        win.present()

    def do_activate(self):
        win = self.get_active_window()
        if not win:
            win = AppWindow(self)
            win.show_all()
            win.show_welcome()
        win.present()

    def do_open(self, files, n_files, hint):
        for f in files:
            path = f.get_path()
            if path:
                self._open_in_window(path)

    def _open_dialog(self):
        parent = self.get_active_window()
        dlg = Gtk.FileChooserNative.new("Open C++ Project", parent, Gtk.FileChooserAction.SELECT_FOLDER, "_Open", "_Cancel")
        rec = system.recent_projects()
        if rec:
            dlg.set_current_folder(os.path.dirname(rec[0]["path"]))
        if dlg.run() == Gtk.ResponseType.ACCEPT:
            path = dlg.get_filename()
            if path:
                win = parent if isinstance(parent, AppWindow) else None
                if win and not win.session:
                    win.open_project(path)
                elif win:
                    win.open_project(path)
                else:
                    self._open_in_window(path)
        dlg.destroy()

    def _about(self):
        d = Gtk.AboutDialog(transient_for=self.get_active_window(), modal=True)
        d.set_program_name("cppgraph")
        d.set_version(__version__)
        d.set_comments("See how a C++ project is connected: includes, inheritance, forward declarations, ownership.\n"
                       "Updates live while you edit and build.")
        d.set_logo_icon_name(APP_ID)
        try:
            d.set_logo(GdkPixbuf.Pixbuf.new_from_file_at_size(ICON_FILE, 96, 96))
        except GLib.Error:
            pass
        d.run()
        d.destroy()

    def _quit(self):
        for w in list(self.get_windows()):
            w.destroy()
        self.quit()


def run(paths: list[str], options: dict) -> int:
    GLib.set_prgname(APP_ID)
    unique = not any(options.get(k) for k in ("build_dir", "exclude", "include_vendor"))
    app = App(options, unique=unique)
    argv = [sys.argv[0]] + [os.path.realpath(p) for p in paths]
    return app.run(argv)


def available() -> bool:
    return Gdk.Display.get_default() is not None
