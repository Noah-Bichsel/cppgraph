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

# ---------------------------------------------------------------------- platform

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


def _config_base() -> str:
    if os.environ.get("XDG_CONFIG_HOME"):
        return os.environ["XDG_CONFIG_HOME"]
    if IS_WIN:
        return os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    if IS_MAC:
        return os.path.expanduser("~/Library/Application Support")
    return os.path.expanduser("~/.config")


def _cache_base() -> str:
    if os.environ.get("XDG_CACHE_HOME"):
        return os.environ["XDG_CACHE_HOME"]
    if IS_WIN:
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "cppgraph", "Cache")
    if IS_MAC:
        return os.path.expanduser("~/Library/Caches")
    return os.path.expanduser("~/.cache")


# Windows: %APPDATA%\cppgraph and %LOCALAPPDATA%\cppgraph\Cache; macOS: ~/Library/Application Support
# and ~/Library/Caches; elsewhere the XDG folders. $XDG_CONFIG_HOME / $XDG_CACHE_HOME win everywhere.
CONFIG_DIR = os.path.join(_config_base(), "cppgraph")
CACHE_DIR = _cache_base() if IS_WIN and not os.environ.get("XDG_CACHE_HOME") else os.path.join(_cache_base(), "cppgraph")
_settings_lock = threading.Lock()


def enable_vt() -> bool:
    """Let a Windows console understand ANSI colours and cursor moves (no-op elsewhere)."""
    if not IS_WIN:
        return True
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.GetStdHandle(-11)
        mode = wintypes.DWORD()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k32.SetConsoleMode(h, mode.value | 0x0001 | 0x0004))  # processed output | VT processing
    except (OSError, AttributeError):
        return False


def pid_alive(pid: int) -> bool:
    """Whether a process exists. (On Windows os.kill(pid, 0) would send it Ctrl+C, so ask the OS.)"""
    if pid <= 0:
        return False
    if IS_WIN:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def replace_file(tmp: str, path: str):
    """os.replace that survives a reader holding the file open on Windows."""
    for i in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not IS_WIN or i == 19:
                raise
            time.sleep(0.02)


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
    replace_file(tmp, path)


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


LAUNCHER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cppgraph-run")


def run_argv() -> list[str]:
    """argv that runs this copy of cppgraph from anywhere, without extra environment."""
    if os.path.isfile(LAUNCHER):  # a checkout: the launcher puts the package on sys.path itself
        if IS_WIN or not os.access(LAUNCHER, os.X_OK):
            return [sys.executable, LAUNCHER]
        return [LAUNCHER]
    return [sys.executable, "-m", "cppgraph"]


def self_command() -> tuple[list[str], dict]:
    """argv + env that run this copy of cppgraph, however it was installed."""
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    argv = run_argv()
    if argv[-1] == "cppgraph" and "-m" in argv:
        env["PYTHONPATH"] = pkg_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return argv, env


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
    """Bring the window of another app to the front, in the background (Linux: KWin or X11)."""
    patterns = [p for p in patterns if p]
    if not patterns or IS_WIN or IS_MAC:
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

# id, label, executables, args, window class patterns (Linux), runs in a terminal
EDITORS = [
    ("clion", "CLion", ["clion", "clion.sh", "clion64"], ["--line", "{line}", "{file}"], ["jetbrains-clion"], False),
    ("code", "Visual Studio Code", ["code", "visual-studio-code"], ["-g", "{file}:{line}"], ["code", "visual-studio-code"], False),
    ("cursor", "Cursor", ["cursor"], ["-g", "{file}:{line}"], ["cursor"], False),
    ("codium", "VSCodium", ["codium", "vscodium"], ["-g", "{file}:{line}"], ["codium"], False),
    ("rider", "Rider", ["rider", "rider.sh", "rider64"], ["--line", "{line}", "{file}"], ["jetbrains-rider"], False),
    ("devenv", "Visual Studio", ["devenv"], ["/Edit", "{file}"], [], False),
    ("xcode", "Xcode", ["xed"], ["--line", "{line}", "{file}"], [], False),
    ("zed", "Zed", ["zed", "zeditor"], ["{file}:{line}"], ["zed"], False),
    ("subl", "Sublime Text", ["subl"], ["{file}:{line}"], ["sublime"], False),
    ("kate", "Kate", ["kate"], ["--line", "{line}", "{file}"], ["org.kde.kate", "kate"], False),
    ("kdevelop", "KDevelop", ["kdevelop"], ["{file}:{line}"], ["kdevelop"], False),
    ("qtcreator", "Qt Creator", ["qtcreator"], ["-client", "{file}:{line}"], ["qtcreator"], False),
    ("notepadpp", "Notepad++", ["notepad++"], ["-n{line}", "{file}"], [], False),
    ("nvim", "Neovim (in a terminal)", ["nvim"], ["+{line}", "{file}"], [], True),
    ("hx", "Helix (in a terminal)", ["hx", "helix"], ["{file}:{line}"], [], True),
]
TERMINAL_EDITORS = {"vim", "nvim", "vi", "nano", "hx", "helix", "micro", "kak", "emacs", "emacsclient", "ne", "joe"}


def _env_dir(var, *rest):
    base = os.environ.get(var)
    return os.path.join(base, *rest) if base else None


def _editor_locations(eid: str) -> list[str]:
    """Where editors install themselves when they are not on PATH (glob patterns, newest last)."""
    home = os.path.expanduser("~")
    if IS_WIN:
        local, pf, pf86 = os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")
        toolbox = os.path.join(local, "JetBrains", "Toolbox", "scripts")
        table = {
            "clion": [os.path.join(toolbox, "clion.cmd"), os.path.join(pf, "JetBrains", "CLion*", "bin", "clion64.exe")],
            "rider": [os.path.join(toolbox, "rider.cmd"), os.path.join(pf, "JetBrains", "JetBrains Rider*", "bin", "rider64.exe")],
            "code": [os.path.join(local, "Programs", "Microsoft VS Code", "bin", "code.cmd"),
                     os.path.join(pf, "Microsoft VS Code", "bin", "code.cmd")],
            "cursor": [os.path.join(local, "Programs", "cursor", "resources", "app", "bin", "cursor.cmd")],
            "codium": [os.path.join(local, "Programs", "VSCodium", "bin", "codium.cmd"), os.path.join(pf, "VSCodium", "bin", "codium.cmd")],
            "devenv": [os.path.join(pf, "Microsoft Visual Studio", "*", "*", "Common7", "IDE", "devenv.exe")],
            "zed": [os.path.join(local, "Programs", "Zed", "bin", "zed.exe")],
            "subl": [os.path.join(pf, "Sublime Text*", "subl.exe")],
            "qtcreator": ["C:\\Qt\\Tools\\QtCreator\\bin\\qtcreator.exe"],
            "notepadpp": [os.path.join(pf, "Notepad++", "notepad++.exe"), os.path.join(pf86, "Notepad++", "notepad++.exe")],
        }
    elif IS_MAC:
        toolbox = os.path.join(home, "Library", "Application Support", "JetBrains", "Toolbox", "scripts")
        apps = ["/Applications", os.path.join(home, "Applications")]
        table = {
            "clion": [os.path.join(toolbox, "clion")] + [f"{a}/CLion*.app/Contents/MacOS/clion" for a in apps],
            "rider": [os.path.join(toolbox, "rider")] + [f"{a}/Rider*.app/Contents/MacOS/rider" for a in apps],
            "code": [f"{a}/Visual Studio Code.app/Contents/Resources/app/bin/code" for a in apps],
            "cursor": [f"{a}/Cursor.app/Contents/Resources/app/bin/cursor" for a in apps],
            "codium": [f"{a}/VSCodium.app/Contents/Resources/app/bin/codium" for a in apps],
            "zed": [f"{a}/Zed.app/Contents/MacOS/cli" for a in apps],
            "subl": [f"{a}/Sublime Text.app/Contents/SharedSupport/bin/subl" for a in apps],
            "qtcreator": [f"{a}/Qt Creator.app/Contents/MacOS/Qt Creator" for a in apps],
        }
    else:
        toolbox = os.path.join(home, ".local", "share", "JetBrains", "Toolbox", "scripts")
        table = {"clion": [os.path.join(toolbox, "clion")], "rider": [os.path.join(toolbox, "rider")]}
    return table.get(eid, [])


def _find_exe(names, eid=None):
    for n in names:
        exe = shutil.which(n)
        if exe:
            return exe
    if eid:
        import glob

        for pat in _editor_locations(eid):
            hits = sorted(glob.glob(pat)) if any(c in pat for c in "*?[") else ([pat] if os.path.isfile(pat) else [])
            if hits:
                return hits[-1]
    return None


def available_editors() -> list[dict]:
    out = []
    for eid, label, exes, _args, _pats, term in EDITORS:
        exe = _find_exe(exes, eid)
        if exe:
            out.append({"id": eid, "label": label, "exe": exe, "terminal": term})
    return out


def editor_choice() -> str:
    """'auto', an editor id, or 'custom'."""
    if os.environ.get("CPPGRAPH_EDITOR"):
        return "env"
    return settings().get("editor", "auto")


def default_opener(path: str) -> list[str] | None:
    """argv that opens a file or folder with the system's default app."""
    if IS_WIN:
        return ["explorer", path]
    if IS_MAC:
        return ["open", path]
    opener = shutil.which("xdg-open")
    return [opener, path] if opener else None


def editor_command(path: str, line: int):
    """-> (argv, display name, window patterns, runs_in_terminal) or (None, None, [], False)."""
    tmpl = os.environ.get("CPPGRAPH_EDITOR") or (settings().get("editor_cmd") if settings().get("editor") == "custom" else None)
    if tmpl:
        argv = [a.replace("{file}", path).replace("{line}", str(line)) for a in shlex.split(tmpl, posix=not IS_WIN)]
        argv = [a[1:-1] if len(a) > 1 and a[0] == a[-1] == '"' else a for a in argv]
        if "{file}" not in tmpl:
            argv.append(path)
        exe = os.path.splitext(os.path.basename(argv[0]))[0]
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
        exe = _find_exe(exes, eid)
        if exe:
            return [exe] + [a.replace("{file}", path).replace("{line}", str(line)) for a in args], label, pats, term
    argv = default_opener(path)
    if argv:
        return argv, "the default app", [], False
    return None, None, [], False


_WIN_NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console flashing up for .cmd launchers
_WIN_NEW_GROUP = 0x00000200  # CREATE_NEW_PROCESS_GROUP: our Ctrl+C does not reach it
_WIN_NEW_CONSOLE = 0x00000010


def _spawn(argv, env=None, cwd=None, new_console=False):
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "env": env, "cwd": cwd}
    if IS_WIN:
        kw["creationflags"] = _WIN_NEW_GROUP | (_WIN_NEW_CONSOLE if new_console else _WIN_NO_WINDOW)
        if new_console:
            kw.pop("stdin"), kw.pop("stdout"), kw.pop("stderr")
    else:
        kw["start_new_session"] = True
    subprocess.Popen(argv, **kw)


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

def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _shell_line(argv, cwd, env_extra=None) -> str:
    pre = "".join(f"{k}={shlex.quote(v)} " for k, v in (env_extra or {}).items())
    return f"cd {shlex.quote(cwd)} && {pre}{shlex.join(argv)}"


# name, argv builder, window class patterns. Builders get (argv, env_extra) where env_extra holds
# variables a terminal that does not inherit our environment (macOS Terminal) must set itself.
def _term_table(title, cwd):
    if IS_WIN:
        return [
            ("wt", lambda a, e=None: ["wt", "-w", "new", "new-tab", "--title", title, "-d", cwd, *a], []),
            ("console", lambda a, e=None: list(a), []),  # a plain console window (CREATE_NEW_CONSOLE)
        ]
    table = [
        ("konsole", lambda a, e=None: ["konsole", "--workdir", cwd, "-p", f"tabtitle={title}", "-e", *a], ["org.kde.konsole", "konsole"]),
        ("kitty", lambda a, e=None: ["kitty", "--title", title, "--directory", cwd, *a], ["kitty"]),
        ("alacritty", lambda a, e=None: ["alacritty", "--title", title, "--working-directory", cwd, "-e", *a], ["alacritty"]),
        ("wezterm", lambda a, e=None: ["wezterm", "start", "--cwd", cwd, "--", *a], ["wezterm"]),
        ("ghostty", lambda a, e=None: ["ghostty", f"--title={title}", f"--working-directory={cwd}", "-e", *a], ["ghostty"]),
        ("foot", lambda a, e=None: ["foot", "--title", title, "--working-directory", cwd, *a], ["foot"]),
        ("gnome-terminal", lambda a, e=None: ["gnome-terminal", "--title", title, "--working-directory", cwd, "--", *a], ["gnome-terminal"]),
        ("ptyxis", lambda a, e=None: ["ptyxis", "--new-window", "--working-directory", cwd, "--", *a], ["ptyxis"]),
        ("kgx", lambda a, e=None: ["kgx", "--working-directory", cwd, "-e", *a], ["kgx"]),
        ("xfce4-terminal", lambda a, e=None: ["xfce4-terminal", "--title", title, "--working-directory", cwd, "-x", *a], ["xfce4-terminal"]),
        ("mate-terminal", lambda a, e=None: ["mate-terminal", "--title", title, "--working-directory", cwd, "-x", *a], ["mate-terminal"]),
        ("lxterminal", lambda a, e=None: ["lxterminal", "-t", title, f"--working-directory={cwd}", "-e", shlex.join(a)], ["lxterminal"]),
        ("tilix", lambda a, e=None: ["tilix", "-t", title, "-w", cwd, "-e", shlex.join(a)], ["tilix"]),
        ("terminator", lambda a, e=None: ["terminator", "-T", title, f"--working-directory={cwd}", "-x", *a], ["terminator"]),
        ("x-terminal-emulator", lambda a, e=None: ["x-terminal-emulator", "-e", *a], []),
        ("xterm", lambda a, e=None: ["xterm", "-T", title, "-e", *a], ["xterm"]),
    ]
    if IS_MAC:
        def osa(app):
            def build(a, e=None):
                line = _shell_line(a, cwd, e)
                if app == "iTerm":
                    script = ('tell application "iTerm"\nactivate\ncreate window with default profile command '
                              + _applescript_str(f"/bin/zsh -lc {shlex.quote(line)}") + "\nend tell")
                else:
                    script = f'tell application "Terminal"\nactivate\ndo script {_applescript_str(line)}\nend tell'
                return ["osascript", "-e", script]
            return build
        mac = [("iterm", osa("iTerm"), []), ("terminal", osa("Terminal"), [])]
        mac_names = [t for t in table if t[0] in ("kitty", "alacritty", "wezterm", "ghostty")]
        return mac_names + mac
    return table


def _terminal_present(name: str) -> bool:
    if IS_WIN:
        return name == "console" or bool(shutil.which(name))
    if IS_MAC and name in ("iterm", "terminal"):
        return name == "terminal" or os.path.isdir("/Applications/iTerm.app")
    return bool(shutil.which(name))


def find_terminal():
    want = settings().get("terminal") or os.environ.get("TERMINAL") or ""
    names = [t[0] for t in _term_table("", "")]
    order = ([os.path.basename(want)] if want else []) + (["konsole"] if is_kde() else []) + names
    for n in order:
        if n in names and _terminal_present(n):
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
    extra = {k: env[k] for k in ("PYTHONPATH",) if env.get(k) and env.get(k) != os.environ.get(k)}
    _spawn(build(list(argv), extra), env=env, cwd=cwd, new_console=(name == "console"))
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
    path = os.path.abspath(path)
    try:
        if IS_WIN:
            subprocess.Popen(f'explorer /select,"{path}"')
            return True
        if IS_MAC:
            _spawn(["open", "-R", path])
            return True
    except OSError:
        return False
    uri = "file://" + quote(path)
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


def _win_copy(text: str) -> bool:
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        if not h:
            return False
        ptr = k32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        k32.GlobalUnlock(h)
        return bool(u32.SetClipboardData(13, h))  # CF_UNICODETEXT; the clipboard owns h now
    finally:
        u32.CloseClipboard()


def copy_text(text: str, term_write=None) -> bool:
    """Put text on the clipboard. term_write, if given, is used for an OSC 52 fallback."""
    if IS_WIN:
        try:
            if _win_copy(text):
                return True
        except (OSError, AttributeError):
            pass
    cands = [["pbcopy"]] if IS_MAC else (["wl-copy"] if is_wayland() else []) + [["xclip", "-selection", "clipboard"], ["xsel", "-ib"]]
    for argv in cands:
        argv = argv if isinstance(argv, list) else [argv]
        if shutil.which(argv[0]):
            try:
                env = dict(os.environ, LANG=os.environ.get("LANG") or "en_US.UTF-8") if IS_MAC else None
                subprocess.run(argv, input=text.encode(), timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env=env, start_new_session=True)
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
