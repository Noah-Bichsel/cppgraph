"""Add cppgraph to the system's app launcher.

* Linux / BSD: freedesktop .desktop files (KDE, GNOME, Xfce... menus), an icon, ~/.local/bin/cppgraph.
* Windows: Start Menu shortcuts (cppgraph and cppgraph (terminal)).
* macOS: ~/Applications/cppgraph.app, which Launchpad and Spotlight pick up.
"""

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


def _python_argv(gui=False) -> list[str]:
    """python (pythonw for a window without a console on Windows) plus a -c that finds this copy."""
    exe = sys.executable
    if gui and system.IS_WIN:
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        exe = w if os.path.isfile(w) else exe
    code = f"import sys; sys.path.insert(0, {os.path.dirname(HERE)!r}); from cppgraph.cli import main; sys.exit(main())"
    return [exe, "-c", code]


def _exec(argv) -> str:
    # Desktop-entry quoting: quote args with spaces, escape % as %%.
    return " ".join(shlex.quote(a).replace("%", "%%") if a not in ("%f", "%F") else a for a in argv)


def install() -> int:
    if system.IS_WIN:
        return _install_windows()
    if system.IS_MAC:
        return _install_mac()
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
    if system.IS_WIN:
        return _uninstall_paths([os.path.join(_win_start_menu(), n) for n in ("cppgraph.lnk", "cppgraph (terminal).lnk")])
    if system.IS_MAC:
        return _uninstall_paths([MAC_APP])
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


def _uninstall_paths(paths) -> int:
    removed = []
    for p in paths:
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p)
            removed.append(p)
        elif os.path.lexists(p):
            os.unlink(p)
            removed.append(p)
    print("Removed:" if removed else "Nothing to remove.")
    for p in removed:
        print(f"  {p}")
    return 0


# -- Windows -----------------------------------------------------------------------------------


def _win_start_menu() -> str:
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming"),
                        "Microsoft", "Windows", "Start Menu", "Programs")


def _win_args(argv) -> str:
    return subprocess.list2cmdline(argv)


def _ps_str(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _install_windows() -> int:
    menu = _win_start_menu()
    os.makedirs(menu, exist_ok=True)
    gui, con = _python_argv(gui=True), _python_argv()
    shortcuts = [("cppgraph.lnk", gui[0], gui[1:] + ["app"], "See how your C++ project is connected"),
                 ("cppgraph (terminal).lnk", con[0], con[1:] + ["tui", "--pick"], "The terminal version of cppgraph")]
    script = ["$s = New-Object -ComObject WScript.Shell"]
    for name, target, args, desc in shortcuts:
        script += [f"$l = $s.CreateShortcut({_ps_str(os.path.join(menu, name))})",
                   f"$l.TargetPath = {_ps_str(target)}", f"$l.Arguments = {_ps_str(_win_args(args))}",
                   f"$l.WorkingDirectory = {_ps_str(os.path.expanduser('~'))}", f"$l.Description = {_ps_str(desc)}",
                   "$l.Save()"]
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(script)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print("Could not create the Start Menu shortcuts:", (r.stderr or r.stdout).strip()[-400:])
        return 1
    print("Added to the Start Menu:")
    for name, *_ in shortcuts:
        print(f"  {os.path.join(menu, name)}")
    if not shutil.which("cppgraph"):
        print("To run `cppgraph` from any terminal, install it with:  pipx install git+https://github.com/Noah-Bichsel/cppgraph")
    print("`cppgraph uninstall` removes the shortcuts again.")
    return 0


# -- macOS -------------------------------------------------------------------------------------

MAC_APP = os.path.expanduser("~/Applications/cppgraph.app")


def _install_mac() -> int:
    contents = os.path.join(MAC_APP, "Contents")
    macos, res = os.path.join(contents, "MacOS"), os.path.join(contents, "Resources")
    os.makedirs(macos, exist_ok=True)
    os.makedirs(res, exist_ok=True)
    run = _python_argv()
    launcher = os.path.join(macos, "cppgraph")
    with open(launcher, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n# Opens the cppgraph window. Made by `cppgraph install`.\n"
                 f"exec {shlex.join(run)} app \"$@\"\n")
    os.chmod(launcher, 0o755)
    icon = _mac_icon(res)
    with open(os.path.join(contents, "Info.plist"), "w", encoding="utf-8") as fh:
        fh.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>cppgraph</string>
  <key>CFBundleDisplayName</key><string>cppgraph</string>
  <key>CFBundleIdentifier</key><string>dev.cppgraph.App</string>
  <key>CFBundleExecutable</key><string>cppgraph</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  {"<key>CFBundleIconFile</key><string>cppgraph</string>" if icon else ""}
  <key>LSUIElement</key><true/>
</dict></plist>
""")
    lsreg = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    if os.path.exists(lsreg):
        subprocess.run([lsreg, "-f", MAC_APP], capture_output=True, timeout=30)
    print(f"Added {MAC_APP}. Find it in Launchpad or Spotlight as “cppgraph”.")
    if not shutil.which("cppgraph"):
        print("To run `cppgraph` from any terminal, install it with:  pipx install git+https://github.com/Noah-Bichsel/cppgraph")
    print("`cppgraph uninstall` removes it again.")
    return 0


def _mac_icon(res_dir) -> bool:
    """Turn the SVG icon into an .icns with the tools macOS ships (qlmanage, sips, iconutil)."""
    import tempfile

    svg = os.path.join(HERE, "web", "icon.svg")
    if not all(shutil.which(t) for t in ("qlmanage", "sips", "iconutil")):
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["qlmanage", "-t", "-s", "1024", "-o", tmp, svg], capture_output=True, timeout=30)
            png = os.path.join(tmp, "icon.svg.png")
            if not os.path.isfile(png):
                return False
            iconset = os.path.join(tmp, "cppgraph.iconset")
            os.makedirs(iconset)
            for size in (16, 32, 128, 256, 512):
                for scale in (1, 2):
                    px = size * scale
                    name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
                    subprocess.run(["sips", "-z", str(px), str(px), png, "--out", os.path.join(iconset, name)],
                                   capture_output=True, timeout=30)
            r = subprocess.run(["iconutil", "-c", "icns", iconset, "-o", os.path.join(res_dir, "cppgraph.icns")],
                               capture_output=True, timeout=30)
            return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
