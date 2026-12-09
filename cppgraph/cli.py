"""Command line entry point.

    cppgraph [PATH]                 the terminal version (same as `cppgraph tui`), live
    cppgraph app [PATH]             the app window, live
    cppgraph install                add cppgraph to the application launcher
    cppgraph claude                 let Claude Code see cppgraph (what you select and its connections)
    cppgraph print [PATH]           render a view to stdout (add --watch to keep it live)
    cppgraph insights [PATH]        list cycles, redundant includes, ...
    cppgraph json [PATH]            dump the whole graph as JSON
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import textwrap
import time

from . import __version__, graph, system
from .project import Project, Watcher

COMMANDS = ("app", "tui", "print", "insights", "json", "serve", "install", "uninstall", "mcp", "claude", "assistant")
PROJECT_MARKERS = ("CMakeLists.txt", "meson.build", "compile_commands.json", "Makefile", "premake5.lua", "xmake.lua")


def looks_like_project(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, m)) for m in PROJECT_MARKERS)


def find_project_root(start: str) -> str | None:
    """The project the folder `start` belongs to: walk up to the git root, or the outermost build-file folder."""
    d = os.path.realpath(start)
    home = os.path.realpath(os.path.expanduser("~"))
    found = None
    while True:
        if looks_like_project(d):
            found = d
        if os.path.exists(os.path.join(d, ".git")):
            return d if found or looks_like_project(d) else found
        parent = os.path.dirname(d)
        if parent == d or d == home:
            return found
        d = parent


def _common(p: argparse.ArgumentParser, optional_path=False):
    if optional_path:
        p.add_argument("path", nargs="?", default=None, help="project root (default: the current folder if it is a project)")
    else:
        p.add_argument("path", nargs="?", default=".", help="project root (default: current directory)")
    p.add_argument("--build-dir", "-B", help="build directory holding compile_commands.json (auto-detected)")
    p.add_argument("--exclude", "-x", action="append", default=[], metavar="DIR",
                   help="skip a directory (relative to the root); repeatable")
    p.add_argument("--include-vendor", action="store_true",
                   help="parse third_party/external/vendor folders like project code")


def _view_opts(p: argparse.ArgumentParser):
    p.add_argument("--view", "-v", choices=graph.VIEWS, default="files", help="which graph to show (default: files)")
    p.add_argument("--focus", "-f", metavar="NAME", help="only show the neighbourhood of this file/class/module")
    p.add_argument("--depth", "-d", type=int, default=1, help="focus depth (default 1)")
    p.add_argument("--dir", choices=("both", "out", "in"), default="both",
                   help="focus direction: out = what it depends on, in = what depends on it")
    p.add_argument("--kinds", "-k", help="comma separated connection kinds to show (see --list-kinds)")
    p.add_argument("--no-libs", action="store_true", help="hide std/third-party libraries")
    p.add_argument("--no-enums", action="store_true", help="hide enums in the types view")
    p.add_argument("--no-isolated", action="store_true", help="hide nodes without connections")
    p.add_argument("--ascii", action="store_true", help="ASCII-only line drawing")


def build_parser():
    ap = argparse.ArgumentParser(prog="cppgraph", description="See how a C++ project is connected: includes, inheritance, forward declarations, ownership and more.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=textwrap.dedent("""
                                 examples:
                                   cppgraph                           terminal version of the project you are in
                                   cppgraph ~/Dev/MyEngine            terminal version of that project, live
                                   cppgraph app                       app window for the project you are in
                                   cppgraph print -v modules          modules graph on stdout
                                   cppgraph print -f Scene.h -d 2     everything within 2 steps of Scene.h
                                   cppgraph print -v types --watch    redraw whenever a file changes
                                   cppgraph assistant key             set up Claude (press a in cppgraph to ask)
                                 """))
    ap.add_argument("--version", action="version", version=f"cppgraph {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    a = sub.add_parser("app", help="the app window")
    _common(a, optional_path=True)
    a.add_argument("--browser", action="store_true", help="use a browser app window instead of the native window")
    a.add_argument("--port", type=int, default=8765, help="port for --browser")
    a.add_argument("--tab", action="store_true", help="with --browser: a normal browser tab")
    a.add_argument("--no-open", action="store_true", help=argparse.SUPPRESS)
    a.add_argument("--host", default="127.0.0.1", help=argparse.SUPPRESS)

    sv = sub.add_parser("serve", help="only run the local server (open the URL in any browser)")
    _common(sv)
    sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--host", default="127.0.0.1", help=argparse.SUPPRESS)

    t = sub.add_parser("tui", help="the terminal version (default)")
    _common(t, optional_path=True)
    t.add_argument("--view", "-v", choices=graph.VIEWS, default="files")
    t.add_argument("--focus", "-f", metavar="NAME")
    t.add_argument("--ascii", action="store_true")
    t.add_argument("--recent", action="store_true", help="open the most recently used project")
    t.add_argument("--pick", action="store_true", help="choose from recent projects")

    sub.add_parser("assistant", help="Claude built into cppgraph: API key, model, limits, usage (see `cppgraph assistant -h`)")
    sub.add_parser("install", help="add cppgraph (and its terminal version) to the application launcher")
    c = sub.add_parser("claude", help="link Claude Code to cppgraph so it sees what you select and its connections")
    c.add_argument("--remove", action="store_true", help="unlink again")
    c.add_argument("--scope", choices=("user", "project", "local"), default="user",
                   help="Claude Code config scope (default: user, every project)")
    mc = sub.add_parser("mcp", help="MCP server for Claude and other AI tools (stdio; started by the client)")
    mc.add_argument("path", nargs="?", default=None, help="fixed project (default: whatever cppgraph window you use)")
    sub.add_parser("uninstall", help="remove the launcher entries again")

    pr = sub.add_parser("print", help="draw a view to stdout")
    _common(pr)
    _view_opts(pr)
    pr.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    pr.add_argument("--no-legend", action="store_true")
    pr.add_argument("--watch", "-w", action="store_true", help="redraw whenever the project changes")
    pr.add_argument("--list-kinds", action="store_true", help="list connection kinds per view and exit")

    i = sub.add_parser("insights", help="list problems and hotspots")
    _common(i)
    i.add_argument("--json", action="store_true")
    i.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    i.add_argument("--strict", action="store_true", help="exit 1 when there are errors (for CI)")

    j = sub.add_parser("json", help="dump the graph as JSON")
    _common(j)
    j.add_argument("--layout", action="store_true", help="include computed positions for each view")
    return ap


def make_project(args) -> Project:
    from . import system

    root = os.path.abspath(os.path.expanduser(args.path))
    if not os.path.isdir(root):
        raise SystemExit(f"cppgraph: {root} is not a directory")
    p = Project(root, build_dir=args.build_dir, exclude=args.exclude, include_vendor=args.include_vendor)
    t0 = time.time()
    p.refresh()
    p.load_seconds = time.time() - t0
    if not p.model.stats["files"]:
        print(f"cppgraph: no C/C++ files found under {root}", file=sys.stderr)
    else:
        try:
            system.add_recent(root, p.model.name, p.model.stats)
        except OSError:
            pass
    return p


def resolve_focus(model, name, view):
    if not name:
        return None, view
    hits = graph.search(model, name, limit=20)
    if not hits:
        raise SystemExit(f"cppgraph: nothing matches '{name}'")
    exact = [h for h in hits if h["label"].lower() == name.lower()]
    pick = (exact or hits)[0]
    same_view = [h for h in (exact or hits) if h["view"] == view]
    if same_view:
        pick = same_view[0]
    return pick["id"], pick["view"]


def cmd_app(args):
    if args.no_open:
        return cmd_serve(args)
    path = args.path
    if path is None:
        path = find_project_root(os.getcwd())
    if path is not None:
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            raise SystemExit(f"cppgraph: {path} does not exist")
    if not args.browser and not (system.IS_WIN or system.IS_MAC):  # the GTK window is Linux/BSD only
        try:
            from . import desktop

            if desktop.available():
                opts = {"build_dir": args.build_dir, "exclude": args.exclude, "include_vendor": args.include_vendor}
                return desktop.run([path] if path else [], opts)
            print("cppgraph: no display for the app window, using the browser", file=sys.stderr)
        except (ImportError, ValueError) as exc:
            print(f"cppgraph: the native window needs GTK 3 and WebKit2GTK ({exc}); using the browser instead", file=sys.stderr)
    args.path = path or "."
    return cmd_serve(args, open_window=True, auto_exit=True)


def cmd_serve(args, open_window=False, auto_exit=False):
    from .server import exit_when_closed, serve

    project = make_project(args)
    watcher = Watcher(project)
    watcher.start()
    httpd, url, how = serve(project, host=args.host, port=args.port, open_window=open_window, app_mode=not getattr(args, "tab", False))
    s = project.model.stats
    tty = bool(sys.stdout) and sys.stdout.isatty()
    b = (lambda x: f"\x1b[1m{x}\x1b[0m") if tty else (lambda x: x)
    g = (lambda x: f"\x1b[32m{x}\x1b[0m") if tty else (lambda x: x)
    m = (lambda x: f"\x1b[2m{x}\x1b[0m") if tty else (lambda x: x)
    print(f"{b('cppgraph')} · {project.name} · {s['files']} files, {s['types']} types, {s['modules']} modules "
          f"{m(f'(scanned in {project.load_seconds:.2f}s)')}")
    print(f"  {g('●')} serving {b(url)}" + (f"  {m('opened in ' + how)}" if how else ""))
    print(f"  {g('●')} watching for changes: saves and rebuilds update the graph live")
    if not project.model.has_compile_db:
        print(m("  no compile_commands.json found; include paths are guessed (configure with -DCMAKE_EXPORT_COMPILE_COMMANDS=ON)"))
    print(m("  Ctrl+C to stop" + (" (it also stops by itself once the window is closed)" if auto_exit and how else "")))
    if auto_exit and how:
        exit_when_closed(httpd)
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print()
    finally:
        watcher.stop()
        httpd.server_close()
    return 0


def pick_project() -> str | None:
    """Plain prompt to choose a project before the full-screen UI starts."""
    from . import system

    recent = [r for r in system.recent_projects() if r.get("exists")][:9]
    tty = sys.stdout.isatty()
    b = (lambda x: f"\x1b[1m{x}\x1b[0m") if tty else (lambda x: x)
    d = (lambda x: f"\x1b[2m{x}\x1b[0m") if tty else (lambda x: x)
    c = (lambda x: f"\x1b[38;2;110;168;254m{x}\x1b[0m") if tty else (lambda x: x)
    print(f"\n  {c('◆')} {b('cppgraph')}  {d('terminal version')}\n")
    if recent:
        width = max(len(r["name"]) for r in recent)
        for i, r in enumerate(recent, 1):
            print(f"  {c(str(i))}  {b(r['name'].ljust(width))}  {d(r['path'])}")
        print()
    try:
        ans = input(f"  {'Number or ' if recent else ''}path to a project folder {d('(Enter = 1)' if recent else '')}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not ans and recent:
        return recent[0]["path"]
    if ans.isdigit() and recent and 1 <= int(ans) <= len(recent):
        return recent[int(ans) - 1]["path"]
    path = os.path.abspath(os.path.expanduser(ans)) if ans else ""
    if path and os.path.isdir(path):
        return path
    if ans:
        print(f"  {ans} is not a folder")
    return None


def cmd_tui(args):
    from . import system
    from .tui import run_tui

    if args.recent and not args.path:
        rec = [r for r in system.recent_projects() if r.get("exists")]
        args.path = rec[0]["path"] if rec else None
    if not args.path and not args.pick:
        args.path = find_project_root(os.getcwd())
    if not args.path:
        args.path = pick_project()
        if not args.path:
            return 1
    print(f"  scanning {os.path.basename(os.path.abspath(args.path))}…", end="\r", flush=True)
    project = make_project(args)
    watcher = Watcher(project)
    watcher.start()
    try:
        run_tui(project, view=args.view, ascii_only=args.ascii, focus=args.focus)
    finally:
        watcher.stop()
    return 0


def _print_once(project, args, color):
    from .termrender import Sgr, legend_lines, render_static, supports_truecolor

    model = project.model
    focus, view = resolve_focus(model, args.focus, args.view)
    kinds = [k.strip() for k in args.kinds.split(",")] if args.kinds else None
    if kinds:
        bad = [k for k in kinds if k not in graph.VIEW_KINDS[view]]
        if bad:
            raise SystemExit(f"cppgraph: {', '.join(bad)} not in the {view} view; choose from {', '.join(graph.VIEW_KINDS[view])}")
    text, tg = render_static(model, view, color=color, ascii_only=args.ascii, kinds=kinds,
                             show_libs=not args.no_libs, show_enums=not args.no_enums,
                             show_isolated=not args.no_isolated, focus=focus, depth=args.depth, direction=args.dir)
    sgr = Sgr(supports_truecolor(), color)
    out = []
    title = f"{model.name} · {graph.VIEW_TITLES[view]}"
    if focus:
        title += f" · focus {model.nodes[focus].label} (depth {args.depth}, {args.dir})"
    title += f" · {len(tg.boxes)} nodes, {len(tg.edges)} connections"
    out.append((sgr.style((230, 237, 243), None, True) if color else "") + title + ("\x1b[0m" if color else ""))
    out.append("")
    out.append(text)
    if not args.no_legend:
        out.append("")
        out.extend(legend_lines(view, sgr, args.ascii))
    return "\n".join(out)


def cmd_print(args):
    if args.list_kinds:
        for v in graph.VIEWS:
            print(f"{v}:")
            for k in graph.VIEW_KINDS[v]:
                print(f"  {k:<12} {graph.EDGE_KINDS[k]['desc']}")
        return 0
    color = args.color == "always" or (args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
    project = make_project(args)
    if not args.watch:
        sys.stdout.write(_print_once(project, args, color) + "\n")
        return 0
    try:
        version = -1
        while True:
            if project.model.version != version:
                version = project.model.version
                frame = _print_once(project, args, color)
                stamp = time.strftime("%H:%M:%S")
                changed = ", ".join(os.path.basename(p) for p in project.model.changed_files[:4])
                sys.stdout.write("\x1b[H\x1b[2J" + frame + f"\n\n\x1b[2mupdated {stamp}{' · ' + changed if changed else ''} · watching, Ctrl+C to stop\x1b[0m\n")
                sys.stdout.flush()
            time.sleep(0.4)
            project.refresh()
    except KeyboardInterrupt:
        return 0


def cmd_insights(args):
    project = make_project(args)
    model = project.model
    if args.json:
        print(json.dumps(graph.insights_json(model), indent=2))
    else:
        color = args.color == "always" or (args.color == "auto" and sys.stdout.isatty() and not os.environ.get("NO_COLOR"))
        col = {"error": "\x1b[1;31m", "warning": "\x1b[1;33m", "info": "\x1b[1;34m"} if color else {"error": "", "warning": "", "info": ""}
        icon = {"error": "✖", "warning": "▲", "info": "●"}
        dim, rst, bold = ("\x1b[2m", "\x1b[0m", "\x1b[1m") if color else ("", "", "")
        width = min(100, shutil.get_terminal_size((100, 20)).columns)
        if not model.insights:
            print("✔ No include cycles, redundant forward declarations, missing headers or other problems found.")
        for ins in model.insights:
            print(f"{col[ins.severity]}{icon[ins.severity]}{rst} {bold}{ins.title}{rst}")
            for line in textwrap.wrap(ins.detail, width - 4):
                print(f"  {dim}{line}{rst}")
            for path, line in ins.refs[:3]:
                print(f"  {dim}→ {path}:{line}{rst}")
        errs = sum(1 for i in model.insights if i.severity == "error")
        warns = sum(1 for i in model.insights if i.severity == "warning")
        print(f"\n{errs} errors, {warns} warnings, {len(model.insights) - errs - warns} notes")
    if args.strict and any(i.severity == "error" for i in model.insights):
        return 1
    return 0


def cmd_json(args):
    project = make_project(args)
    model = project.model
    out = {
        "name": model.name, "root": model.root, "version": model.version, "stats": model.stats,
        "nodes": [{"id": n.id, "label": n.label, "kind": n.kind, "group": n.group, "path": n.path, "line": n.line,
                   "flags": sorted(n.flags), "metrics": n.metrics} for n in model.nodes.values()],
        "views": {v: {"nodes": model.view_nodes[v],
                      "edges": [{"source": e.source, "target": e.target, "kind": e.kind, "label": e.label,
                                 "weight": e.weight, "flags": sorted(e.flags),
                                 "refs": [list(r) for r in e.refs[:20]]} for e in model.edges[v]]}
                  for v in graph.VIEWS},
        "insights": graph.insights_json(model),
    }
    if args.layout:
        out["layout"] = {v: graph.web_layout(model, v) for v in graph.VIEWS}
    json.dump(out, sys.stdout, indent=1)
    sys.stdout.write("\n")
    return 0


def cmd_install(args):
    from . import install

    return install.install()


def cmd_uninstall(args):
    from . import install

    return install.uninstall()


def cmd_mcp(args):
    from . import claude

    return claude.serve(os.path.abspath(os.path.expanduser(args.path)) if args.path else None)


def cmd_claude(args):
    from . import claude

    return claude.link(remove=args.remove, scope=args.scope)


def _setup_console():
    """Windows: UTF-8 output and ANSI colours in the console."""
    if not system.IS_WIN:
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    system.enable_vt()


def main(argv=None):
    _setup_console()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help", "--version")):
        # The terminal version by default; piped into another program, print the graph instead.
        argv.insert(0, "tui" if sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty() else "print")
    if argv[0] == "assistant":
        from . import assistant

        return assistant.cli(argv[1:])
    args = build_parser().parse_args(argv)
    handler = {"app": cmd_app, "tui": cmd_tui, "print": cmd_print, "insights": cmd_insights, "json": cmd_json,
               "serve": cmd_serve, "install": cmd_install, "uninstall": cmd_uninstall,
               "mcp": cmd_mcp, "claude": cmd_claude}[args.cmd]
    try:
        return handler(args) or 0
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130
