<p align="center">
  <img src="cppgraph/web/icon.svg" width="88" alt="cppgraph logo">
</p>

<h1 align="center">cppgraph</h1>

<p align="center">
  <b>See how your C++ project is connected.</b><br>
  Includes, inheritance, ownership, forward declarations and CMake links as a live graph,<br>
  in a desktop app or right in your terminal.
</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white">
  <a href="https://github.com/Noah-Bichsel/cppgraph/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Noah-Bichsel/cppgraph/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Linux, macOS, Windows" src="https://img.shields.io/badge/platform-Linux%20%C2%B7%20macOS%20%C2%B7%20Windows-0b0f16">
  <img alt="No pip dependencies" src="https://img.shields.io/badge/pip%20dependencies-none-2ea043">
  <img alt="Claude built in" src="https://img.shields.io/badge/Claude-built%20in-d97757?logo=anthropic&logoColor=white">
</p>

<p align="center">
  <a href="#run-it">Run it</a> ·
  <a href="#platforms">Platforms</a> ·
  <a href="#three-views">Views</a> ·
  <a href="#in-the-terminal">Terminal</a> ·
  <a href="#claude">Claude</a> ·
  <a href="#the-app">Keys and menus</a>
</p>

<p align="center">
  <img src="docs/images/types.png" alt="cppgraph showing the class hierarchy of a game engine" width="100%">
</p>

## Why

In a C++ project, a one-line change to a header can rebuild half the code, a class can depend on
another through a member three files away, and a module can link a library it never uses.
cppgraph reads your sources and CMake files and draws all of it, so you can see:

- **who includes what**, and how many `.cpp` files a header drags into every rebuild;
- **who inherits from, owns or points to whom**, with the file and line behind every line on the graph;
- **how your CMake targets depend on each other**, including links nothing uses and includes nothing links;
- **problems worth fixing**: include cycles, missing include guards, includes that are never used,
  redundant forward declarations.

It updates live while you edit and build, opens any node in your editor at the right line, and
has [Claude](#claude) built in to explain what you are looking at.

Runs on Linux, macOS and Windows with Python 3.10+ and nothing else to install
([details](#platforms)). The screenshots show [Phoenix Engine](https://github.com/Noah-Bichsel/Phoenix-Engine).

## Run it

```sh
pipx install git+https://github.com/Noah-Bichsel/cppgraph   # or: pip install --user git+https://…
cppgraph install                           # once: adds cppgraph to the app launcher / Start Menu / Applications
cppgraph                                   # the terminal version of the project you are in
cppgraph ~/Dev/MyEngine                    # the terminal version of that project
cppgraph app                               # the app window for the project you are in
cppgraph app ~/Dev/MyEngine                # the app window for that project
cppgraph print -v modules ~/Dev/MyEngine
cppgraph print -f Scene.h -d 2             # only what is within 2 steps of Scene.h
cppgraph print -v types --watch            # redraw in place whenever a file changes
cppgraph insights                          # cycles, redundant includes, missing guards… (--strict for CI)
cppgraph json --layout > graph.json
cppgraph serve ~/Dev/MyEngine              # only the local server, open the URL in any browser
```

Or run it straight from a clone, without installing: `git clone https://github.com/Noah-Bichsel/cppgraph`,
then `./cppgraph-run` (Windows: `py cppgraph-run`) in place of `cppgraph`. On Linux,
`./cppgraph-run install` also links it into `~/.local/bin`.

`cppgraph` and `cppgraph app` work out the project from the folder you are in, also from a
subfolder such as `src/` (they walk up to the git root or the outermost `CMakeLists.txt`). Outside
a project, the terminal version lists your recent projects and the app shows its start screen.
Piped into another program (`cppgraph | less`), `cppgraph` prints the graph instead.

On Linux there is one app process: running `cppgraph app <path>` again opens another window in it.
Launcher entries: **cppgraph** (the app, with "New Window" and "Terminal Version" in its right-click
menu) and **cppgraph (terminal)**. `cppgraph uninstall` removes them.

## Platforms

| | Linux (any distro) | macOS | Windows 10 / 11 |
|---|---|---|---|
| App window | native GTK window, or a browser app window | Chrome / Edge / Brave app window, else your default browser | Edge (built in) or Chrome app window |
| Terminal version | any terminal | Terminal, iTerm2, kitty, WezTerm, Ghostty… | Windows Terminal or the console |
| `cppgraph install` | app menu entries, icon, `~/.local/bin/cppgraph` | `~/Applications/cppgraph.app` (Launchpad, Spotlight) | Start Menu shortcuts |
| Claude API key kept in | Secret Service (KWallet, GNOME Keyring) | Keychain | Credential Manager |
| Settings | `~/.config/cppgraph` | `~/Library/Application Support/cppgraph` | `%APPDATA%\cppgraph` |
| Caches, chats | `~/.cache/cppgraph` | `~/Library/Caches/cppgraph` | `%LOCALAPPDATA%\cppgraph\Cache` |

`$XDG_CONFIG_HOME` and `$XDG_CACHE_HOME` override the folders on every system. Outside Linux the app
runs in a chromeless browser window and stops by itself a little after you close it.

**Linux: the native window** uses GTK 3 and WebKit2GTK through PyGObject. Without them
`cppgraph app` opens a browser app window instead, so this is optional:

| Distro | Packages |
|---|---|
| Arch, CachyOS, Manjaro, EndeavourOS | `sudo pacman -S python-gobject webkit2gtk-4.1` |
| Debian, Ubuntu, Mint, Pop!_OS | `sudo apt install python3-gi gir1.2-webkit2-4.1` |
| Fedora | `sudo dnf install python3-gobject webkit2gtk4.1` |
| openSUSE | `sudo zypper install python3-gobject typelib-1_0-WebKit2-4_1` |
| Alpine | `sudo apk add py3-gobject3 webkit2gtk-4.1` |

With pipx, install with `pipx install --system-site-packages …` so cppgraph can see the system's
PyGObject. Clipboard copy uses `wl-copy`, `xclip` or `xsel` when present (and OSC 52 in the terminal
otherwise).

**C++ projects on Windows.** MSVC, clang-cl and MinGW compile databases all work (Ninja or Makefile
generators write `compile_commands.json`; Visual Studio's own generator does not, so cppgraph then
guesses include paths from the CMake files). Paths are matched without regard to case, as Windows does.

## Three views

<table>
  <tr>
    <td width="50%"><img src="docs/images/modules.png" alt="Modules view"></td>
    <td width="50%"><img src="docs/images/files-focus.png" alt="Files view focused on one header"></td>
  </tr>
  <tr>
    <td><b>Modules</b>: CMake targets and how they include and link each other. Orange lines are
    links with no header included.</td>
    <td><b>Files</b> in focus mode: only what <code>Scene.h</code> touches. The panel shows how many
    <code>.cpp</code> files recompile when you edit it.</td>
  </tr>
</table>

| View    | Nodes                         | Connections |
|---------|-------------------------------|-------------|
| Modules | CMake targets (or folders)    | include, library include, *links only* (`target_link_libraries` with no header included) |
| Files   | headers, sources, libraries   | include, implements (`.cpp` → its header), forward declaration, library include |
| Types   | classes, structs, enums       | inherits, owns (by value / `unique_ptr`), points to (`T*`, `T&`, `shared_ptr`), uses (off by default), friend, nested |

Every connection kind has its own colour, line style and arrow end, in the app and in the terminal:

```
──────▼  include             ━━━━━━△  inherits (hollow triangle at the base)
┄┄┄┄┄┄▽  implements          ◆──────▾  owns (diamond at the owner)
┈┈┈┈┈┈∨  forward declaration  ◇──────▾  points to
┈┈┈┈┈┈▾  library include     ⊕┈┈┈┈┈┈▾  nested type
══════▼  links only          red     part of an include cycle
```

## In the terminal

`cppgraph` on its own opens the terminal version: the same graph, drawn with box-drawing
characters, with mouse support, search, focus mode and the details panel.

<p align="center">
  <img src="docs/images/terminal-version.png" alt="The cppgraph terminal version" width="100%">
</p>

The app has the same look one click away (**Terminal** in the top bar, or `Ctrl+T`), and a light
theme:

<table>
  <tr>
    <td width="50%"><img src="docs/images/terminal-look.png" alt="Terminal look inside the app"></td>
    <td width="50%"><img src="docs/images/light.png" alt="Light theme, focused on one class"></td>
  </tr>
</table>

## Live updates

A watcher polls the project (0.4 s) and only re-parses files that changed. It also watches
`CMakeLists.txt` and `compile_commands.json`, so a re-configure or a build updates the graph too.
Changed nodes flash briefly. If a save leaves a file half-written, the last good graph stays up.

For exact include paths, configure with `-DCMAKE_EXPORT_COMPILE_COMMANDS=ON`. It is found
automatically in `build*/`, `cmake-build-*/` or `out/`; otherwise pass `-B <dir>`.

## The app

- **Graph / Terminal** switch (top bar or `Ctrl+T`): the terminal look draws the same character
  graph as the terminal version, with crisp box-drawing lines, inside the app.
- **Ctrl+right-click** or **Ctrl+click** a node: open it in your editor at the right line.
- **Right-click**: menu for the node (open, focus, only what it depends on / what depends on it,
  copy path, show in file manager, open in the terminal version) or for the background.
- Menu bar: File (Open Project `Ctrl+O`, Open Recent, New Window `Ctrl+Shift+N`, Open Terminal
  Version `Ctrl+Shift+T`), View (`Ctrl+1/2/3`, zoom, `F11`), Go (search `Ctrl+F`, back/forward
  `Alt+←/→`, focus), Node (`Ctrl+E` open, `Ctrl+Shift+C` copy path), Tools (`F5` rescan, `Ctrl+,`
  choose editor), Help (`F1` all shortcuts).
- Single keys work too: `1 2 3` views, `/` search, arrows walk, `Enter` focus, `Esc` back, `?` shortcuts.
- Drag the edge of the sidebar, the details panel or the Claude panel to resize it; double-click
  the edge to reset. Widths are remembered across runs.
- Your view, filters, look and theme are remembered per project (in the [settings folder](#platforms)).

## Terminal version keys

`← ↑ → ↓` walk between nodes · `hjkl` pan (shift: faster) · mouse: click, drag, wheel; click empty
space to clear the selection · `+ -` or **Ctrl+wheel** zoom out and back in (zoomed out, nodes become
one-line labels and lines fine dots), `0` back to 100%, `z` the whole graph ·
**right-click** a node for its menu (`m` for the selected one) · **Ctrl+right-click** or
**Ctrl+click** opens it in your editor (`o` too) · `y` copy path · `Enter` focus on the selected
node · `[ ]` focus depth · `d` focus direction · `Esc` back · `1 2 3` / `Tab` views · `/` search ·
`g` legend (number keys toggle kinds) · `e u n` libraries, unconnected, enums · `i` insights ·
drag the side panel's left border to resize it (double-click it to reset) · `?` help · `q` quit.

## Open in editor

The editor comes from **Choose Editor…** (`Ctrl+,` in the app), or `$CPPGRAPH_EDITOR`, for example
`CPPGRAPH_EDITOR='code -g {file}:{line}'` or `CPPGRAPH_EDITOR='nvim +{line} {file}'`. Otherwise
it picks the first of CLion, VS Code, Cursor, VSCodium, Rider, Visual Studio, Xcode, Zed, Sublime Text,
Kate, KDevelop, Qt Creator and Notepad++ (found on `PATH` or where they usually install, such as JetBrains
Toolbox), then the system's default app for the file. A terminal editor (vim, nvim, helix…) takes over the terminal version and gives it
back when you quit.

**The editor comes to the front.** Windows and macOS do this themselves. On KDE Plasma (Wayland), KWin's focus-stealing prevention stops an
already running editor from raising itself when it is handed a file. cppgraph therefore asks KWin
directly, over D-Bus, to activate the editor's window (preferring the window whose title has the file
or project name), using a tiny temporary KWin script. It also passes an xdg-activation token
where it can, and uses `xdotool` on X11.

## Claude

### Built in (your API key)

Click **Claude** in the app's top bar (Ctrl+L), or press **a** in the app or the terminal version,
and ask. Claude sees what you selected and all of its connections, follows them with cppgraph's
tools (describe a node, trace a path, insights, read source files read-only) and can select nodes
in your window to show you what it means. Code references like `Scene.h:42` open in your editor;
names in backticks select the node.

Setup: install the Anthropic SDK (`pipx inject cppgraph anthropic`, `pip install anthropic`, or
`sudo pacman -S python-anthropic`), then paste a key from console.anthropic.com → API keys into the
panel (or `cppgraph assistant key`). The key is kept in the system's password store (Keychain on
macOS, Credential Manager on Windows, Secret Service on Linux), or in a file only you can read if
there is none; `ANTHROPIC_API_KEY` and an `ant auth login` sign-in also work. The key never reaches the web page: the conversation runs
in cppgraph's Python process.

<p align="center">
  <img src="docs/images/claude-settings.png" alt="Claude settings: model, effort and spending limits" width="85%">
</p>

Limits (Claude ▸ Settings and Limits, Ctrl+Shift+L, or `cppgraph assistant limits`):

| Setting | Default | |
|---|---|---|
| Daily / monthly budget | $2 / $20 | checked before every request, including each tool step; *Stop Claude* or *Only warn* |
| Per question | $0.50 | stops one question that keeps calling tools |
| Longest reply | 16,000 tokens | bounds what a single reply can cost (shown in settings) |
| Tool steps | 12 per question | |
| Model / effort | Opus 5.5 / medium | Sonnet 5.5, Haiku 5.5, Fable 5.2; low…max |

Every request is logged to `usage.jsonl` in the settings folder with its tokens and an estimated cost
(list prices; the Anthropic Console is what bills). Settings ▸ Usage and `cppgraph assistant usage`
show today, this month, the last 30 days and per model. For a hard cap enforced by Anthropic too,
set a spend limit on the Console (Settings ▸ Limits). Conversations are saved per project in
the cache folder and shared by the app and the terminal version; **New chat** forgets one.

### Claude Code (MCP)

`cppgraph claude` links Claude Code to cppgraph (it runs `claude mcp add --scope user cppgraph`;
`cppgraph claude --remove` undoes it). In a new Claude Code session, Claude can then:

- see what you have selected in any open cppgraph window (app or terminal version) and every
  connection it has, with the file and line behind each: just ask "why is this connected to X?";
- describe any file, type or module, find how two things are connected ("why does Renderer.h end
  up including Window.h?"), and read the project overview and insights;
- select or focus a node in your open window to show you what it means.

The server is `cppgraph mcp` (stdio), so it also works with Claude Desktop or any other MCP
client. In the app, right-click a node → **Copy for Claude** copies the same description to paste
into any chat.

## Tests

```sh
python3 -m unittest discover tests
```

CI runs them on Linux, macOS and Windows (Python 3.10 and 3.13) and in Fedora, Debian, Arch, Alpine
and openSUSE containers.
