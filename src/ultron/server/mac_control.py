"""Ultron Mac control (macOS): open/close apps, system status, cache cleanup,
login items.

Same interface and tool names as pc_control (TOOLS, NAMES, run, execute), so
the brain's prompt works unchanged on a Mac.

Safety model (OWASP LLM06 "excessive agency"), same as pc_control: read-only
and low-risk actions run directly. Closing apps, deleting files and changing
login items are only *prepared* here and returned as {"confirm": ...}; the
brain runs ``execute()`` only after the user's next message is a clear yes.
Websites the user didn't name themselves also need a yes (pc_control's logic).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Open/launch an app on the user's Mac by name (e.g. Safari, Chrome, Finder, TextEdit, VS Code, Spotify, Calculator, System Settings, Terminal).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_website",
            "description": (
                "Open a website in the USER'S OWN everyday browser just for them to look at, or search Google when given plain words. "
                "If the user says 'your browser'/'Ultron browser', or you will need to read, click, type or press keys "
                "on the site, use browser_open instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url_or_search": {"type": "string"}},
                "required": ["url_or_search"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_status",
            "description": "Current CPU, RAM and disk usage of the Mac plus the apps using the most memory.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_app",
            "description": "Quit a running Mac app by name (asks the user to confirm first; unsaved work may be lost).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clean_temp_files",
            "description": "Free disk space by deleting temporary and cache files older than a week (shows the size and asks the user to confirm first).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "startup_apps",
            "description": "List apps that open automatically when the user logs in to the Mac (login items).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_startup_app",
            "description": "Add or remove an app from the Mac's login items (asks the user to confirm first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["name", "enabled"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

# Never offered for quitting: these are macOS itself or Ultron's own stack.
_PROTECTED = {
    "finder",
    "dock",
    "systemuiserver",
    "windowserver",
    "loginwindow",
    "controlcenter",
    "notificationcenter",
    "python",
    "python3",
    "node",
    "uv",
    "ollama",
    "ultron",
    "ultronbar",
    "terminal",  # likely hosting Ultron's own server
}

_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "code": "Visual Studio Code",
    "visual studio code": "Visual Studio Code",
    "file explorer": "Finder",
    "explorer": "Finder",
    "files": "Finder",
    "finder": "Finder",
    "settings": "System Settings",
    "system preferences": "System Settings",
    "control panel": "System Settings",
    "notepad": "TextEdit",
    "text editor": "TextEdit",
    "calc": "Calculator",
    "task manager": "Activity Monitor",
    "cmd": "Terminal",
    "command prompt": "Terminal",
    "powershell": "Terminal",
    "paint": "Preview",
    "itunes": "Music",
    "apple music": "Music",
    "word": "Microsoft Word",
    "excel": "Microsoft Excel",
    "powerpoint": "Microsoft PowerPoint",
    "outlook": "Microsoft Outlook",
    "teams": "Microsoft Teams",
}

_APP_DIRS = [
    Path("/Applications"),
    Path("/Applications/Utilities"),
    Path("/System/Applications"),
    Path("/System/Applications/Utilities"),
    Path.home() / "Applications",
]


# -- helpers -------------------------------------------------------------------


def _osascript(script: str, timeout: int = 15) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _as_str(s: str) -> str:
    """Quote *s* as an AppleScript string literal (no injection)."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _installed_apps() -> dict[str, str]:
    """lowercase name -> real app name, for every .app in the usual folders."""
    found: dict[str, str] = {}
    for d in _APP_DIRS:
        try:
            for p in d.iterdir():
                if p.suffix == ".app":
                    found.setdefault(p.stem.lower(), p.stem)
        except OSError:
            pass
    return found


def resolve_app(name: str) -> str | None:
    """Best installed app name for what the user said, or None."""
    key = re.sub(r"\s+", " ", name.lower().strip()).removesuffix(".app")
    if not key:
        return None
    apps = _installed_apps()
    alias = _ALIASES.get(key)
    if alias and alias.lower() in apps:
        return apps[alias.lower()]
    if key in apps:
        return apps[key]
    starts = sorted((n for n in apps if n.startswith(key)), key=len)
    if starts:
        return apps[starts[0]]
    inside = sorted((n for n in apps if len(key) >= 3 and key in n), key=len)
    if inside:
        return apps[inside[0]]
    return alias  # e.g. Finder lives in CoreServices; `open -a` still finds it


def _running_apps() -> list[str]:
    """Names of visible (Dock) apps that are running."""
    r = _osascript(
        'tell application "System Events" to get name of every application process '
        "whose background only is false"
    )
    if r.returncode != 0:
        return []
    return [n.strip() for n in r.stdout.split(",") if n.strip()]


def _match_running(name: str) -> str | None:
    want = name.lower().strip().removesuffix(".app")
    target = (_ALIASES.get(want) or want).lower()
    running = _running_apps()
    for n in running:
        if n.lower() == target:
            return n
    for n in running:
        if len(want) >= 3 and (want in n.lower() or target in n.lower()):
            return n
    return None


def _dir_size(path: Path, older_than: float) -> tuple[int, int]:
    size = count = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f), follow_symlinks=False)
                if st.st_mtime < older_than:
                    size += st.st_size
                    count += 1
            except OSError:
                pass
    return size, count


def _temp_dirs() -> list[Path]:
    # ponytail: only the user's own temp and cache folders; never system ones.
    dirs = [Path(tempfile.gettempdir()), Path.home() / "Library" / "Caches"]
    return [d for d in dict.fromkeys(dirs) if d.is_dir()]


_TEMP_AGE_S = 7 * 86400


def _login_items() -> list[str]:
    r = _osascript(
        'tell application "System Events" to get the name of every login item'
    )
    if r.returncode != 0:
        return []
    return [n.strip() for n in r.stdout.split(",") if n.strip()]


# -- tools (called by the brain) ------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    """Run a tool. Returns a result, or {"confirm": text, "action": ..., "args": ...}."""
    if name == "open_app":
        target = str(args.get("name", "")).strip()[:100]
        app = resolve_app(target)
        if not app:
            return f"I couldn't find an app called {target} on this Mac."
        r = subprocess.run(
            ["open", "-a", app], capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            return f"I couldn't find an app called {target} on this Mac."
        return f"Opened {app}."

    if name == "open_website":
        from ultron.server import pc_control  # platform-neutral; same URL safety

        return pc_control.run(name, args, said)

    if name == "system_status":
        disk = shutil.disk_usage("/")
        mem = psutil.virtual_memory()
        heavy: dict[str, float] = {}
        for p in psutil.process_iter(["name", "memory_info"]):
            try:
                n = p.info["name"] or "?"
                heavy[n] = heavy.get(n, 0.0) + p.info["memory_info"].rss / 2**20
            except (psutil.Error, AttributeError, TypeError):
                pass
        top = sorted(heavy.items(), key=lambda kv: -kv[1])[:6]
        return {
            "cpu_pct": psutil.cpu_percent(0.3),
            "ram_used_pct": mem.percent,
            "ram_free_gb": round(mem.available / 2**30, 1),
            "disk_free_gb": round(disk.free / 2**30, 1),
            "disk_used_pct": round(disk.used / disk.total * 100),
            "top_apps_by_memory": [{"app": n, "ram_mb": round(m)} for n, m in top],
        }

    if name == "close_app":
        target = str(args.get("name", "")).strip()[:100]
        app = _match_running(target)
        if not app or app.lower() in _PROTECTED:
            return f"{target} isn't running (or it's a system app I won't quit)."
        return {
            "confirm": f"I'm about to quit {app}. Unsaved work there may be lost. Say yes to quit it, or cancel.",
            "action": "close_app",
            "args": {"name": app},
        }

    if name == "clean_temp_files":
        cutoff = time.time() - _TEMP_AGE_S
        total = count = 0
        for d in _temp_dirs():
            s, c = _dir_size(d, cutoff)
            total, count = total + s, count + c
        if not count:
            return "There are no old temp or cache files to clean."
        return {
            "confirm": f"I can delete {count} temp and cache files older than a week, freeing about "
            f"{total / 2**20:.0f} MB. Apps rebuild caches as needed. Say yes to clean them, or cancel.",
            "action": "clean_temp",
            "args": {},
        }

    if name == "startup_apps":
        return {"startup_apps": [{"name": n, "enabled": True} for n in _login_items()]}

    if name == "set_startup_app":
        target = str(args.get("name", "")).strip()[:100]
        enable = bool(args.get("enabled"))
        if enable:
            app = resolve_app(target)
            if not app:
                return f"I couldn't find an app called {target} on this Mac."
            path = next(
                (
                    str(d / f"{app}.app")
                    for d in _APP_DIRS
                    if (d / f"{app}.app").exists()
                ),
                None,
            )
            if path is None:
                return f"I couldn't find where {app} is installed."
            return {
                "confirm": f"I'm about to make {app} open when you log in. Say yes to confirm, or cancel.",
                "action": "set_startup",
                "args": {"name": app, "enabled": True, "path": path},
            }
        hit = next(
            (n for n in _login_items() if target and target.lower() in n.lower()), None
        )
        if hit is None:
            return f"No login item matches {target}."
        return {
            "confirm": f"I'm about to stop {hit} opening when you log in. Say yes to confirm, or cancel.",
            "action": "set_startup",
            "args": {"name": hit, "enabled": False},
        }

    return f"Unknown Mac tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Run a user-approved action prepared by run()."""
    if action == "open_url":
        from ultron.server import pc_control

        return pc_control.execute(action, args)

    if action == "close_app":
        app = str(args["name"])
        r = _osascript(f"quit app {_as_str(app)}", timeout=20)
        if r.returncode != 0:
            return f"{app} didn't quit (it may be asking to save something)."
        return f"Quit {app}."

    if action == "clean_temp":
        cutoff = time.time() - _TEMP_AGE_S
        freed = deleted = 0
        for d in _temp_dirs():
            for root, _dirs, files in os.walk(d):
                for f in files:
                    path = os.path.join(root, f)
                    try:
                        st = os.stat(path, follow_symlinks=False)
                        if st.st_mtime < cutoff:
                            os.remove(path)
                            freed += st.st_size
                            deleted += 1
                    except OSError:
                        pass  # in use or protected: skip
        return f"Done. Deleted {deleted} files and freed about {freed / 2**20:.0f} MB. Files in use were skipped."

    if action == "set_startup":
        name = str(args["name"])
        if args.get("enabled"):
            script = (
                'tell application "System Events" to make login item at end with properties '
                f"{{path:{_as_str(str(args['path']))}, hidden:false}}"
            )
        else:
            script = (
                f'tell application "System Events" to delete login item {_as_str(name)}'
            )
        r = _osascript(script)
        if r.returncode != 0:
            return f"macOS wouldn't change the login items ({r.stderr.strip()[:120]})."
        return f"{name} will {'now' if args.get('enabled') else 'no longer'} open when you log in."

    return f"Unknown action {action}"
