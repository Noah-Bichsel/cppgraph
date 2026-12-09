"""Add cppgraph to the desktop's application launcher (freedesktop .desktop files)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys

from . import system

APP_ID = "dev.cppgraph.App"
TERM_ID = "dev.cppgraph.Terminal"
DATA = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
APPS = os.path.join(DATA, "applications")
ICON_DIR = os.path.join(DATA, "icons", "hicolor", "scalable", "apps")
HERE = os.path.dirname(os.path.abspath(__file__))
LAUNCHER = os.path.join(os.path.dirname(HERE), "cppgraph-run")


def _run_argv() -> list[str]:
    if os.path.isfile(LAUNCHER) and os.access(LAUNCHER, os.X_OK):
        return [LAUNCHER]
    return ["env", f"PYTHONPATH={os.path.dirname(HERE)}", sys.executable, "-m", "cppgraph"]


def _exec(argv) -> str:
    # Desktop-entry quoting: quote args with spaces, escape % as %%.
    return " ".join(shlex.quote(a).replace("%", "%%") if a not in ("%f", "%F") else a for a in argv)


def install() -> int:
    run = _run_argv()
    os.makedirs(APPS, exist_ok=True)
    os.makedirs(ICON_DIR, exist_ok=True)
    shutil.copyfile(os.path.join(HERE, "web", "icon.svg"), os.path.join(ICON_DIR, f"{APP_ID}.svg"))

    term_action = ""
    term = system.find_terminal()
    if term:
        build = next(b for n, b, _p in system._term_table("cppgraph", os.path.expanduser("~")) if n == term)
        term_action = f"""
[Desktop Action terminal]
Name=Terminal Version
Icon={APP_ID}
Exec={_exec(build(run + ["tui", "--pick"]))}
"""
    app_entry = f"""[Desktop Entry]
Type=Application
Version=1.5
Name=cppgraph
GenericName=C++ Dependency Graph
Comment=See how your C++ project is connected: includes, inheritance, forward declarations
Exec={_exec(run + ["app", "%f"])}
Icon={APP_ID}
Terminal=false
Categories=Development;GTK;
Keywords=C++;cpp;graph;include;dependency;inheritance;CMake;header;
StartupNotify=true
StartupWMClass={APP_ID}
Actions=new-window;{"terminal;" if term_action else ""}

[Desktop Action new-window]
Name=New Window
Exec={_exec(run + ["app"])}
{term_action}"""
    term_entry = f"""[Desktop Entry]
Type=Application
Version=1.5
Name=cppgraph (terminal)
GenericName=C++ Dependency Graph in the terminal
Comment=The terminal version of cppgraph
Exec={_exec(run + ["tui", "--pick"])}
Icon={APP_ID}
Terminal=true
Categories=Development;ConsoleOnly;
Keywords=C++;cpp;graph;include;dependency;terminal;tui;
"""
    written = []
    for name, text in ((APP_ID, app_entry), (TERM_ID, term_entry)):
        path = os.path.join(APPS, f"{name}.desktop")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)
        written.append(path)
    bin_link = os.path.expanduser("~/.local/bin/cppgraph")
    linked = False
    if os.path.isfile(LAUNCHER) and not os.path.lexists(bin_link):
        os.makedirs(os.path.dirname(bin_link), exist_ok=True)
        os.symlink(LAUNCHER, bin_link)
        linked = True
    _refresh()
    print("Added to the application launcher:")
    for p in written:
        print(f"  {p}")
    print(f"  {os.path.join(ICON_DIR, APP_ID + '.svg')}")
    if linked:
        print(f"  {bin_link} -> {LAUNCHER}")
    print("Search for “cppgraph” in the launcher. `cppgraph uninstall` removes it again.")
    return 0


def uninstall() -> int:
    removed = []
    for p in (os.path.join(APPS, f"{APP_ID}.desktop"), os.path.join(APPS, f"{TERM_ID}.desktop"),
              os.path.join(ICON_DIR, f"{APP_ID}.svg")):
        if os.path.exists(p):
            os.unlink(p)
            removed.append(p)
    _refresh()
    print("Removed:" if removed else "Nothing to remove.")
    for p in removed:
        print(f"  {p}")
    return 0


def _refresh():
    for argv in (["update-desktop-database", APPS], ["kbuildsycoca6"], ["kbuildsycoca5"],
                 ["gtk-update-icon-cache", "-q", "-t", os.path.join(DATA, "icons", "hicolor")]):
        if shutil.which(argv[0]):
            try:
                subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
