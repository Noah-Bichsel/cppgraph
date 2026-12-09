"""Talking to the rest of the desktop: editors, terminals, the file manager,
the clipboard, window activation, and cppgraph's own settings files.

Window activation matters on Wayland. A program that was not clicked may not
raise its own window, so an editor that receives "open this file" from us only
flashes in the taskbar. On KDE we ask KWin directly (a tiny KWin script over
D-Bus) to activate the editor's window. Where we have one we also pass an
xdg-activation token, and on X11 we fall back to xdotool.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

# ---------------------------------------------------------------------- settings

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "cppgraph")
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "cppgraph")
_settings_lock = threading.Lock()


def _read_json(name, default):
    try:
        with open(os.path.join(CONFIG_DIR, name), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(name, data):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    path = os.path.join(CONFIG_DIR, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def settings() -> dict:
    with _settings_lock:
        s = _read_json("settings.json", {})
        return s if isinstance(s, dict) else {}


def update_settings(**changes):
    with _settings_lock:
        s = _read_json("settings.json", {})
        if not isinstance(s, dict):
            s = {}
        for k, v in changes.items():
            if v is None:
                s.pop(k, None)
            else:
                s[k] = v
        _write_json("settings.json", s)
        return s


def recent_projects() -> list[dict]:
    items = _read_json("recent.json", [])
    out = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and isinstance(it.get("path"), str):
            it["exists"] = os.path.isdir(it["path"])
            out.append(it)
    return out


def add_recent(path: str, name: str | None = None, stats: dict | None = None):
    path = os.path.realpath(path)
    with _settings_lock:
        items = [it for it in _read_json("recent.json", []) if isinstance(it, dict) and it.get("path") != path]
        entry = {"path": path, "name": name or os.path.basename(path), "opened": time.time()}
        if stats:
            entry["stats"] = {k: stats.get(k) for k in ("files", "types", "modules", "lines")}
        items.insert(0, entry)
        _write_json("recent.json", items[:14])


def remove_recent(path: str):
    with _settings_lock:
        items = [it for it in _read_json("recent.json", []) if isinstance(it, dict) and it.get("path") != path]
        _write_json("recent.json", items)


# ---------------------------------------------------------------------- environment


def is_kde() -> bool:
    return "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")


def is_wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"


def self_command() -> tuple[list[str], dict]:
    """argv + env that run this copy of cppgraph, however it was installed."""
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return [sys.executable, "-m", "cppgraph"], env


# ---------------------------------------------------------------------- window activation

_raise_lock = threading.Lock()
_unload_timer: threading.Timer | None = None

_KWIN_SCRIPT = r"""
(function () {
  const pats = %(pats)s;
  const prefer = %(prefer)s;
  const onlyNew = %(only_new)s;
  const deadline = Date.now() + %(ms)d;
  const known = new Set();
  function list() { return workspace.windowList ? workspace.windowList() : workspace.clientList(); }
  function ident(w) { return [w.resourceClass, w.resourceName, w.desktopFileName].map(function (x) { return String(x || "").toLowerCase(); }).join(" "); }
  function matches(w) { if (!w.normalWindow) return false; const s = ident(w); return pats.some(function (p) { return s.indexOf(p) >= 0; }); }
  function score(w) { const c = String(w.caption || "").toLowerCase(); let s = 0; for (const p of prefer) if (p && c.indexOf(p) >= 0) s += 2; return s; }
  function activate(w) {
    if (w.minimized) w.minimized = false;
    if (workspace.windowList) workspace.activeWindow = w; else workspace.activeClient = w;
  }
  let best = null, bestScore = -1;
  for (const w of list()) {
    known.add(w);
    if (!onlyNew && matches(w)) { const s = score(w); if (s > bestScore) { best = w; bestScore = s; } }
  }
  if (best) activate(best);
  const sig = workspace.windowAdded || workspace.clientAdded;
  sig.connect(function (w) {
    if (Date.now() > deadline || known.has(w) || !matches(w)) return;
    activate(w);
    // Some apps map the window before they are ready to take focus: insist once more.
    const again = function (w2) { if (w2 === w) activate(w); };
    if (w.windowShown) w.windowShown.connect(again);
  });
})();
"""


def _gdbus(*args, timeout=3.0):
    return subprocess.run(["gdbus", "call", "--session", *args], capture_output=True, text=True, timeout=timeout)


def _kwin_raise(patterns, prefer, only_new, wait):
    global _unload_timer
    if not shutil.which("gdbus"):
        return False
    script = _KWIN_SCRIPT % {
        "pats": json.dumps([p.lower() for p in patterns]),
        "prefer": json.dumps([p.lower() for p in prefer if p]),
        "only_new": "true" if only_new else "false",
        "ms": int(wait * 1000),
    }
    os.makedirs(CACHE_DIR, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="raise-", suffix=".js", dir=CACHE_DIR)
    with os.fdopen(fd, "w") as fh:
        fh.write(script)
    name = "cppgraph_raise"
    dest = ["--dest", "org.kde.KWin"]
    try:
        with _raise_lock:
            if _unload_timer:
                _unload_timer.cancel()
            _gdbus(*dest, "--object-path", "/Scripting", "--method", "org.kde.kwin.Scripting.unloadScript", name)
            r = _gdbus(*dest, "--object-path", "/Scripting", "--method", "org.kde.kwin.Scripting.loadScript", path, name)
            digits = "".join(c for c in r.stdout if c.isdigit() or c == "-")
            if r.returncode != 0 or not digits or digits.startswith("-"):
                return False
            sid = int(digits)
            ok = False
            for obj in (f"/Scripting/Script{sid}", f"/{sid}"):
                if _gdbus(*dest, "--object-path", obj, "--method", "org.kde.kwin.Script.run").returncode == 0:
                    ok = True
                    break
            if not ok:
                ok = _gdbus(*dest, "--object-path", "/Scripting", "--method", "org.kde.kwin.Scripting.start").returncode == 0

            def unload():
                try:
                    _gdbus(*dest, "--object-path", "/Scripting", "--method", "org.kde.kwin.Scripting.unloadScript", name)
                finally:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

            _unload_timer = threading.Timer(wait + 1.0, unload)
            _unload_timer.daemon = True
            _unload_timer.start()
            return ok
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _x11_raise(patterns, prefer, only_new, wait):
    if not shutil.which("xdotool"):
        return False
    end = time.time() + min(wait, 20)
    before = set()
    for p in patterns:
        r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", p], capture_output=True, text=True)
        before |= set(r.stdout.split())
    while time.time() < end:
        for p in patterns:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", p], capture_output=True, text=True)
            ids = r.stdout.split()
            cand = [i for i in ids if i not in before] if only_new else ids
            if cand:
                subprocess.run(["xdotool", "windowactivate", cand[-1]], capture_output=True)
                return True
        time.sleep(0.3)
    return False


def raise_window(patterns, prefer=(), only_new=False, wait=30.0, delay=0.0):
    """Bring the window of another app to the front, in the background."""
    patterns = [p for p in patterns if p]
    if not patterns:
        return

    def run():
        if delay:
            time.sleep(delay)
        if is_kde() and _kwin_raise(patterns, list(prefer), only_new, wait):
            return
        if os.environ.get("DISPLAY") and not is_wayland():
            _x11_raise(patterns, list(prefer), only_new, wait)

    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------- editors

# id, label, executables, args, window class patterns, runs in a terminal
EDITORS = [
    ("clion", "CLion", ["clion", "clion.sh"], ["--line", "{line}", "{file}"], ["jetbrains-clion"], False),
    ("code", "Visual Studio Code", ["code", "visual-studio-code"], ["-g", "{file}:{line}"], ["code", "visual-studio-code"], False),
    ("codium", "VSCodium", ["codium", "vscodium"], ["-g", "{file}:{line}"], ["codium"], False),
    ("rider", "Rider", ["rider", "rider.sh"], ["--line", "{line}", "{file}"], ["jetbrains-rider"], False),
    ("zed", "Zed", ["zed", "zeditor"], ["{file}:{line}"], ["zed"], False),
    ("subl", "Sublime Text", ["subl"], ["{file}:{line}"], ["sublime"], False),
    ("kate", "Kate", ["kate"], ["--line", "{line}", "{file}"], ["org.kde.kate", "kate"], False),
    ("kdevelop", "KDevelop", ["kdevelop"], ["{file}:{line}"], ["kdevelop"], False),
    ("qtcreator", "Qt Creator", ["qtcreator"], ["-client", "{file}:{line}"], ["qtcreator"], False),
    ("nvim", "Neovim (in a terminal)", ["nvim"], ["+{line}", "{file}"], [], True),
    ("hx", "Helix (in a terminal)", ["hx", "helix"], ["{file}:{line}"], [], True),
]
TERMINAL_EDITORS = {"vim", "nvim", "vi", "nano", "hx", "helix", "micro", "kak", "emacs", "emacsclient", "ne", "joe"}
_TOOLBOX = os.path.expanduser("~/.local/share/JetBrains/Toolbox/scripts")


def _find_exe(names):
    for n in names:
        exe = shutil.which(n)
        if exe:
            return exe
        p = os.path.join(_TOOLBOX, n)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def available_editors() -> list[dict]:
    out = []
    for eid, label, exes, _args, _pats, term in EDITORS:
        exe = _find_exe(exes)
        if exe:
            out.append({"id": eid, "label": label, "exe": exe, "terminal": term})
    return out


def editor_choice() -> str:
    """'auto', an editor id, or 'custom'."""
    if os.environ.get("CPPGRAPH_EDITOR"):
        return "env"
    return settings().get("editor", "auto")


def editor_command(path: str, line: int):
    """-> (argv, display name, window patterns, runs_in_terminal) or (None, None, [], False)."""
    tmpl = os.environ.get("CPPGRAPH_EDITOR") or (settings().get("editor_cmd") if settings().get("editor") == "custom" else None)
    if tmpl:
        argv = [a.replace("{file}", path).replace("{line}", str(line)) for a in shlex.split(tmpl)]
        if "{file}" not in tmpl:
            argv.append(path)
        exe = os.path.basename(argv[0])
        patterns = [exe.lower()]
        for eid, _label, exes, _a, pats, _t in EDITORS:
            if exe in exes:
                patterns = pats or patterns
        return argv, exe, patterns, exe in TERMINAL_EDITORS
    choice = settings().get("editor", "auto")
    order = EDITORS if choice in ("auto", None) else [e for e in EDITORS if e[0] == choice] + list(EDITORS)
    for eid, label, exes, args, pats, term in order:
        if choice in ("auto", None) and term:
            continue  # never pick a terminal editor on our own
        exe = _find_exe(exes)
        if exe:
            return [exe] + [a.replace("{file}", path).replace("{line}", str(line)) for a in args], label, pats, term
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener:
        return [opener, path], "the default app", [], False
    return None, None, [], False


def _spawn(argv, env=None, cwd=None):
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, env=env, cwd=cwd)


def activation_env(token: str | None) -> dict:
    env = dict(os.environ)
    if token:
        env["XDG_ACTIVATION_TOKEN"] = token
        env["DESKTOP_STARTUP_ID"] = token
    return env


def open_in_editor(path: str, line: int = 1, prefer=(), token: str | None = None, in_terminal_ok=True) -> dict:
    """Open path:line in the user's editor and bring the editor to the front."""
    argv, name, patterns, term = editor_command(path, max(1, int(line or 1)))
    if not argv:
        return {"ok": False, "error": "no editor found"}
    try:
        if term:
            if not in_terminal_ok:
                return {"ok": False, "terminal": argv, "editor": name}
            spawn_terminal(argv, title=os.path.basename(path), cwd=os.path.dirname(path), token=token)
        else:
            _spawn(argv, env=activation_env(token))
            raise_window(patterns, prefer=[os.path.basename(path), *prefer], wait=45.0)
    except OSError as exc:
        return {"ok": False, "error": str(exc), "editor": name}
    return {"ok": True, "editor": name}


# ---------------------------------------------------------------------- terminals

# name, argv builder, window class patterns
def _term_table(title, cwd):
    return [
        ("konsole", lambda a: ["konsole", "--workdir", cwd, "-p", f"tabtitle={title}", "-e", *a], ["org.kde.konsole", "konsole"]),
        ("kitty", lambda a: ["kitty", "--title", title, "--directory", cwd, *a], ["kitty"]),
        ("alacritty", lambda a: ["alacritty", "--title", title, "--working-directory", cwd, "-e", *a], ["alacritty"]),
        ("wezterm", lambda a: ["wezterm", "start", "--cwd", cwd, "--", *a], ["wezterm"]),
        ("ghostty", lambda a: ["ghostty", f"--title={title}", f"--working-directory={cwd}", "-e", *a], ["ghostty"]),
        ("foot", lambda a: ["foot", "--title", title, "--working-directory", cwd, *a], ["foot"]),
        ("gnome-terminal", lambda a: ["gnome-terminal", "--title", title, "--working-directory", cwd, "--", *a], ["gnome-terminal"]),
        ("ptyxis", lambda a: ["ptyxis", "--new-window", "--working-directory", cwd, "--", *a], ["ptyxis"]),
        ("xfce4-terminal", lambda a: ["xfce4-terminal", "--title", title, "--working-directory", cwd, "-x", *a], ["xfce4-terminal"]),
        ("xterm", lambda a: ["xterm", "-T", title, "-e", *a], ["xterm"]),
    ]


def find_terminal():
    want = settings().get("terminal") or os.environ.get("TERMINAL") or ""
    names = [t[0] for t in _term_table("", "")]
    order = ([os.path.basename(want)] if want else []) + (["konsole"] if is_kde() else []) + names
    for n in order:
        if n in names and shutil.which(n):
            return n
    return None


def spawn_terminal(argv, title="cppgraph", cwd=None, env=None, token=None) -> str:
    cwd = cwd or os.path.expanduser("~")
    name = find_terminal()
    if not name:
        raise OSError("no terminal emulator found (set $TERMINAL)")
    build, pats = next((b, p) for n, b, p in _term_table(title, cwd) if n == name)
    env = dict(env or os.environ)
    if token:
        env["XDG_ACTIVATION_TOKEN"] = token
        env["DESKTOP_STARTUP_ID"] = token
    _spawn(build(list(argv)), env=env, cwd=cwd)
    raise_window(pats, prefer=[title], only_new=True, wait=15.0)
    return name


def open_tui(root: str, view: str | None = None, focus: str | None = None, token=None) -> str:
    base, env = self_command()
    argv = base + ["tui", root]
    if view:
        argv += ["--view", view]
    if focus:
        argv += ["--focus", focus]
    return spawn_terminal(argv, title=f"cppgraph · {os.path.basename(root)}", cwd=root, env=env, token=token)


# ---------------------------------------------------------------------- file manager, clipboard


def reveal(path: str, token=None) -> bool:
    """Show a file selected in the file manager."""
    uri = "file://" + quote(os.path.abspath(path))
    ok = False
    if shutil.which("gdbus"):
        try:
            r = _gdbus("--dest", "org.freedesktop.FileManager1", "--object-path", "/org/freedesktop/FileManager1",
                       "--method", "org.freedesktop.FileManager1.ShowItems", f"['{uri}']", token or "")
            ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
    if not ok:
        opener = shutil.which("xdg-open")
        if not opener:
            return False
        _spawn([opener, os.path.dirname(path)], env=activation_env(token))
    raise_window(["org.kde.dolphin", "dolphin", "nautilus", "thunar", "nemo", "pcmanfm"],
                 prefer=[os.path.basename(os.path.dirname(path))], wait=8.0, delay=0.6)
    return True


def copy_text(text: str, term_write=None) -> bool:
    """Put text on the clipboard. term_write, if given, is used for an OSC 52 fallback."""
    for argv in (["wl-copy"] if is_wayland() else []) + [["xclip", "-selection", "clipboard"], ["xsel", "-ib"]]:
        argv = argv if isinstance(argv, list) else [argv]
        if shutil.which(argv[0]):
            try:
                subprocess.run(argv, input=text.encode(), timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    if term_write:
        term_write("\x1b]52;c;" + base64.b64encode(text.encode()).decode() + "\x07")
        return True
    return False


# ---------------------------------------------------------------------- UI preferences


def ui_prefs(root: str) -> dict:
    data = _read_json("ui.json", {})
    if not isinstance(data, dict):
        data = {}
    return {"project": data.get("projects", {}).get(os.path.realpath(root)), "theme": data.get("theme"),
            "panels": data.get("panels") or {}, "chat": data.get("chat")}


def save_ui_prefs(root: str, prefs=None, theme=None, panels=None, chat=None):
    with _settings_lock:
        data = _read_json("ui.json", {})
        if not isinstance(data, dict):
            data = {}
        if prefs is not None:
            data.setdefault("projects", {})[os.path.realpath(root)] = prefs
            if len(data["projects"]) > 60:
                for k in list(data["projects"])[:-60]:
                    del data["projects"][k]
        if theme in ("dark", "light"):
            data["theme"] = theme
        if isinstance(panels, dict):  # panel widths in px, shared by every project
            data["panels"] = {k: int(v) for k, v in panels.items()
                              if (k in ("left", "right", "chat") and isinstance(v, (int, float)) and 100 <= v <= 3000)
                              or (k in ("tui_side", "tui_chat") and isinstance(v, (int, float)) and 10 <= v <= 1000)}
        if isinstance(chat, bool):
            data["chat"] = chat
        _write_json("ui.json", data)
