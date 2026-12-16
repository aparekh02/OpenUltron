"""Ultron file tools: open, browse, read, write, edit, move, copy, rename,
delete (to the Trash) and search files and folders anywhere on the Mac.

Same interface as pc_control: TOOLS, NAMES, run(name, args, said), execute().

Paths: '~/x', '/abs/x', 'Desktop/x' (relative to home), a bare home folder
name ('downloads'), or a number from the last list_folder/search_files result.

Policy:
- Full access (ULTRON_CODE_FULL_ACCESS=1): everything runs right away.
- Otherwise: delete, overwrite, move and running programs/scripts are held for
  a yes, and secret-looking files (.env, keys, ssh) aren't read.
- Always: delete goes to the Trash (recoverable, never rm), and '/', the home
  folder and top-level system folders can't be deleted or moved.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_MAC = sys.platform == "darwin"
_HOME = Path.home()
_S = {"type": "string"}
_B = {"type": "boolean"}
_I = {"type": "integer"}


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props,
                **({"required": required} if required else {}),
            },
        },
    }


_PATH = {
    "type": "string",
    "description": "File or folder: '~/Desktop/notes.txt', '/Users/me/x', 'Downloads', or a number from the last listing.",
}
TOOLS = [
    _fn(
        "open_path",
        "Open a file (in its default app, or 'app' e.g. TextEdit/Preview/Cursor) or a folder (in Finder).",
        {"path": _PATH, "app": _S},
        ["path"],
    ),
    _fn(
        "reveal_in_finder",
        "Show a file or folder selected in a Finder window.",
        {"path": _PATH},
        ["path"],
    ),
    _fn(
        "list_folder",
        "List what's inside a folder (names, sizes, dates), newest first.",
        {"path": _PATH, "show_hidden": _B},
        ["path"],
    ),
    _fn(
        "search_files",
        "Find files/folders by name (or by text inside them with in_content=true) under a folder (default: home). Uses Spotlight.",
        {"query": _S, "folder": _PATH, "in_content": _B},
        ["query"],
    ),
    _fn(
        "file_info",
        "Size, dates, type and item count of a file or folder.",
        {"path": _PATH},
        ["path"],
    ),
    _fn(
        "read_file",
        "Read a text file (or text of a PDF/Word/RTF doc).",
        {"path": _PATH, "max_chars": _I},
        ["path"],
    ),
    _fn(
        "write_file",
        "Create or replace a text file with 'content' (mode 'append' adds to the end). Creates parent folders.",
        {"path": _PATH, "content": _S, "mode": _S},
        ["path", "content"],
    ),
    _fn(
        "edit_file",
        "Replace text in a file: every 'find' becomes 'replace'.",
        {"path": _PATH, "find": _S, "replace": _S},
        ["path", "find", "replace"],
    ),
    _fn(
        "make_folder",
        "Create a folder (and any missing parents).",
        {"path": _PATH},
        ["path"],
    ),
    _fn(
        "move_path",
        "Move or rename a file/folder. If 'to' is an existing folder it goes inside it.",
        {"path": _PATH, "to": _PATH},
        ["path", "to"],
    ),
    _fn(
        "copy_path",
        "Copy a file/folder. If 'to' is an existing folder the copy goes inside it.",
        {"path": _PATH, "to": _PATH},
        ["path", "to"],
    ),
    _fn(
        "delete_path",
        "Move a file or folder to the Trash (recoverable).",
        {"path": _PATH},
        ["path"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_HOME_DIRS = {
    p.name.lower(): p
    for p in (
        _HOME / n
        for n in (
            "Desktop",
            "Documents",
            "Downloads",
            "Pictures",
            "Movies",
            "Music",
            "Applications",
            "projects",
        )
    )
}
_HOME_DIRS.update(
    {
        "videos": _HOME / "Movies",
        "home": _HOME,
        "home folder": _HOME,
        "trash": _HOME / ".Trash",
    }
)
_PROTECTED = (
    {Path("/"), _HOME}
    | {
        Path(p)
        for p in (
            "/System",
            "/Library",
            "/Applications",
            "/Users",
            "/usr",
            "/bin",
            "/sbin",
            "/etc",
            "/var",
            "/private",
            "/opt",
            "/Volumes",
        )
    }
    | {p for p in _HOME_DIRS.values()}
)
_SECRET = re.compile(
    r"(^|/)(\.env(\.\w+)?|\.ssh|\.aws|\.gnupg|\.netrc|id_rsa|id_ed25519|cloud-keys[^/]*|[^/]*\.(pem|key|p12|pfx|kdbx))($|/)|Keychains",
    re.I,
)
_RISKY = {
    ".app",
    ".command",
    ".sh",
    ".zsh",
    ".bash",
    ".pkg",
    ".mpkg",
    ".dmg",
    ".scpt",
    ".applescript",
    ".workflow",
    ".terminal",
    ".py",
    ".js",
    ".jar",
    ".exe",
    ".bat",
    ".ps1",
}
_LAST: list[Path] = []


def full_access() -> bool:
    return os.environ.get("ULTRON_CODE_FULL_ACCESS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class PathError(ValueError):
    pass


def resolve(raw: Any, near: Path | None = None) -> Path:
    """near: a bare new name ('groceries.txt') means that folder (rename in place)."""
    s = str(raw if raw is not None else "").strip().strip("'\"`")
    if not s:
        raise PathError("Which file or folder?")
    if s.isdigit() and _LAST:
        i = int(s) - 1
        if 0 <= i < len(_LAST):
            return _LAST[i]
        raise PathError(f"There's no item {s} in the last listing.")
    low = s.lower().removeprefix("my ").removeprefix("the ")
    low = re.sub(r"\s+(folder|directory)$", "", low)
    if low in _HOME_DIRS:
        return _HOME_DIRS[low]
    if s == "~" or s.startswith("~/"):
        s = str(_HOME / s[2:])
    p = Path(os.path.expandvars(os.path.expanduser(s)))
    if (
        near is not None
        and not p.is_absolute()
        and len(p.parts) == 1
        and p.parts[0].lower() not in _HOME_DIRS
    ):
        return near / p
    if not p.is_absolute():
        first = p.parts[0].lower()
        p = (
            _HOME_DIRS[first].joinpath(*p.parts[1:])
            if first in _HOME_DIRS
            else _HOME / p
        )
    return Path(os.path.normpath(p))


def show(p: Path) -> str:
    try:
        rel = p.relative_to(_HOME)
        return "~" if str(rel) == "." else f"~/{rel}"
    except ValueError:
        return str(p)


def _protected(p: Path) -> bool:
    try:
        r = p.resolve()
    except OSError:
        r = p
    return p in _PROTECTED or r in _PROTECTED


def _hold(say: str, action: str, args: dict) -> dict | str:
    if full_access():
        return execute(action, args)
    return {
        "confirm": say + " Say yes to go ahead, or cancel.",
        "action": action,
        "args": args,
    }


def _size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _when(t: float) -> str:
    return f"{datetime.fromtimestamp(t):%d %b %Y %H:%M}"


def _open(p: Path, app: str = "") -> str:
    if not p.exists():
        return f"{show(p)} doesn't exist."
    cmd = ["open", "-a", app, str(p)] if app else ["open", str(p)]
    if not _MAC:
        os.startfile(str(p))  # noqa: S606 -- the user's own request
        return f"Opened {show(p)}."
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if r.returncode:
        return f"Couldn't open {show(p)}{' in ' + app if app else ''}: {(r.stderr or '').strip()[:200]}"
    return f"Opened {show(p)}{' in ' + app if app else (' in Finder' if p.is_dir() else '')}."


def _list(p: Path, hidden: bool) -> Any:
    if not p.is_dir():
        return (
            f"{show(p)} is not a folder." if p.exists() else f"{show(p)} doesn't exist."
        )
    items = []
    for c in p.iterdir():
        if c.name.startswith(".") and not hidden:
            continue
        try:
            st = c.stat()
        except OSError:
            continue
        items.append((st.st_mtime, c, st))
    items.sort(key=lambda x: x[0], reverse=True)
    _LAST[:] = [c for _, c, _ in items[:60]]
    rows = [
        {
            "number": i + 1,
            "name": c.name + ("/" if c.is_dir() else ""),
            "size": "" if c.is_dir() else _size(st.st_size),
            "modified": _when(m),
        }
        for i, (m, c, st) in enumerate(items[:60])
    ]
    return {
        "untrusted": f"the folder {show(p)}",
        "data": {"folder": show(p), "count": len(items), "items": rows},
    }


def _search(query: str, folder: Path, content: bool) -> Any:
    if not folder.is_dir():
        return f"{show(folder)} is not a folder."
    hits: list[Path] = []
    if _MAC and shutil.which("mdfind"):
        args = ["mdfind", "-onlyin", str(folder)] + (
            [query] if content else ["-name", query]
        )
        try:
            out = subprocess.run(
                args, capture_output=True, text=True, timeout=20
            ).stdout
            hits = [
                Path(x)
                for x in out.splitlines()
                if x and "/." not in x[len(str(folder)) :]
            ]
        except subprocess.TimeoutExpired:
            hits = []
    if not hits and not content:  # Spotlight off/unindexed: walk the tree (capped)
        q = query.lower()
        seen = 0
        for dp, dirs, files in os.walk(folder):
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and d not in {"node_modules", "Library", "__pycache__", ".venv"}
            ]
            for n in dirs + files:
                seen += 1
                if q in n.lower():
                    hits.append(Path(dp) / n)
            if seen > 80000 or len(hits) > 200:
                break

    def mtime(x: Path) -> float:
        try:
            return x.stat().st_mtime
        except OSError:
            return 0

    hits = sorted(hits, key=mtime, reverse=True)[:25]
    _LAST[:] = hits
    if not hits:
        return f"Nothing matching '{query}' under {show(folder)}."
    return {
        "untrusted": "file names on the Mac",
        "data": [
            {
                "number": i + 1,
                "path": show(h) + ("/" if h.is_dir() else ""),
                "modified": _when(mtime(h)),
            }
            for i, h in enumerate(hits)
        ],
    }


def _info(p: Path) -> Any:
    if not p.exists():
        return f"{show(p)} doesn't exist."
    st = p.stat()
    info: dict[str, Any] = {
        "path": show(p),
        "type": "folder" if p.is_dir() else (p.suffix.lstrip(".") or "file"),
        "modified": _when(st.st_mtime),
        "created": _when(getattr(st, "st_birthtime", st.st_ctime)),
    }
    if p.is_dir():
        total, count = 0, 0
        for dp, _, files in os.walk(p):
            for f in files:
                count += 1
                try:
                    total += os.lstat(os.path.join(dp, f)).st_size
                except OSError:
                    pass
            if count > 100000:
                break
        info.update(
            items=sum(1 for _ in p.iterdir()), files_inside=count, size=_size(total)
        )
    else:
        info["size"] = _size(st.st_size)
    return info


def _text_of(p: Path) -> str:
    ext = p.suffix.lower()
    if _MAC and ext in {
        ".docx",
        ".doc",
        ".rtf",
        ".rtfd",
        ".odt",
        ".pages",
        ".html",
        ".webarchive",
    }:
        r = subprocess.run(
            ["textutil", "-convert", "txt", "-stdout", str(p)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if r.returncode == 0:
            return r.stdout
    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # optional

            return "\n".join(
                (pg.extract_text() or "") for pg in PdfReader(str(p)).pages[:40]
            )
        except Exception:
            if _MAC:
                r = subprocess.run(
                    ["mdls", "-raw", "-name", "kMDItemTextContent", str(p)],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                if r.returncode == 0 and r.stdout.strip() not in {"", "(null)"}:
                    return r.stdout
            return "(couldn't extract text from this PDF)"
    data = p.read_bytes()
    if b"\0" in data[:4096]:
        return f"(binary file, {_size(len(data))}; open it instead)"
    return data.decode("utf-8", errors="replace")


def _trash(p: Path) -> str:
    if _MAC and Path("/usr/bin/trash").exists():  # macOS 15+: Trash with "Put Back"
        r = subprocess.run(
            ["/usr/bin/trash", str(p)], capture_output=True, text=True, timeout=30
        )
        if r.returncode == 0 and not p.exists():
            return f"Moved {show(p)} to the Trash."
    if _MAC:
        quoted = str(p).replace("\\", "\\\\").replace('"', '\\"')
        script = f'tell application "Finder" to delete (POSIX file "{quoted}" as alias)'
        r = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=30
        )
        if r.returncode == 0 and not p.exists():
            return f"Moved {show(p)} to the Trash."
    trash = _HOME / ".Trash"
    trash.mkdir(exist_ok=True)
    dest = trash / p.name
    if dest.exists():
        dest = trash / f"{p.stem} {time.strftime('%H-%M-%S')}{p.suffix}"
    shutil.move(str(p), str(dest))
    return f"Moved {show(p)} to the Trash."


def _dest(src: Path, to: Path) -> Path:
    return to / src.name if to.is_dir() else to


def run(name: str, args: dict[str, Any], said: str) -> Any:
    try:
        p = resolve(
            args.get("path") if name != "search_files" else (args.get("folder") or "~")
        )
    except PathError as exc:
        return str(exc)

    if name == "open_path":
        app = str(args.get("app") or "").strip()
        if not app and p.suffix.lower() in _RISKY and p.is_file():
            return _hold(
                f"{p.name} is a program or script; opening it runs it.",
                "open_path",
                {"path": str(p)},
            )
        return _open(p, app)
    if name == "reveal_in_finder":
        if not p.exists():
            return f"{show(p)} doesn't exist."
        subprocess.run(["open", "-R", str(p)], check=False, timeout=20)
        return f"Showing {show(p)} in Finder."
    if name == "list_folder":
        return _list(p, bool(args.get("show_hidden")))
    if name == "search_files":
        q = str(args.get("query") or "").strip()
        return _search(q, p, bool(args.get("in_content"))) if q else "Search for what?"
    if name == "file_info":
        return _info(p)
    if name == "read_file":
        if not p.is_file():
            return (
                f"{show(p)} is a folder; use list_folder."
                if p.is_dir()
                else f"{show(p)} doesn't exist."
            )
        if _SECRET.search(str(p)) and not full_access():
            return f"{p.name} looks like a secrets file; I don't read those."
        limit = max(200, min(int(args.get("max_chars") or 12000), 60000))
        text = _text_of(p)
        more = f"\n…({len(text) - limit} more characters)" if len(text) > limit else ""
        return {"untrusted": f"the file {show(p)}", "data": text[:limit] + more}
    if name == "write_file":
        content = str(args.get("content") if args.get("content") is not None else "")
        mode = (
            "append" if str(args.get("mode", "")).lower().startswith("app") else "write"
        )
        a = {"path": str(p), "content": content, "mode": mode}
        if p.is_dir():
            return f"{show(p)} is a folder."
        if mode == "write" and p.exists() and p.stat().st_size:
            return _hold(
                f"I'm about to replace the contents of {show(p)}.", "write_file", a
            )
        return execute("write_file", a)
    if name == "edit_file":
        if not p.is_file():
            return f"{show(p)} doesn't exist."
        find = str(args.get("find") or "")
        text = p.read_text(encoding="utf-8", errors="replace")
        n = text.count(find) if find else 0
        if not n:
            return f"'{find[:80]}' isn't in {show(p)}; read_file it first."
        return _hold(
            f"I'm about to change {n} place{'s' if n > 1 else ''} in {show(p)}.",
            "edit_file",
            {"path": str(p), "find": find, "replace": str(args.get("replace") or "")},
        )
    if name == "make_folder":
        return execute("make_folder", {"path": str(p)})
    if name in {"move_path", "copy_path"}:
        if not p.exists():
            return f"{show(p)} doesn't exist."
        try:
            to = resolve(args.get("to"), near=p.parent)
        except PathError as exc:
            return str(exc)
        if name == "move_path" and _protected(p):
            return f"I won't move {show(p)}; it's a system or top-level folder."
        dest = _dest(p, to)
        if dest.exists():
            return f"{show(dest)} already exists; pick another name or delete it first."
        a = {"path": str(p), "to": str(dest)}
        if name == "copy_path":
            return execute("copy_path", a)
        return _hold(f"I'm about to move {show(p)} to {show(dest)}.", "move_path", a)
    if name == "delete_path":
        if not p.exists() and not p.is_symlink():
            return f"{show(p)} doesn't exist."
        if _protected(p):
            return f"I won't delete {show(p)}; it's a system or top-level folder."
        return _hold(
            f"I'm about to move {show(p)} to the Trash.",
            "delete_path",
            {"path": str(p)},
        )
    raise ValueError(f"unknown tool {name}")


def execute(action: str, args: dict[str, Any]) -> str:
    """Run an action (approved by the user, or full access)."""
    p = Path(args["path"])
    if action == "open_path":
        return _open(p, args.get("app", ""))
    if action == "write_file":
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a" if args["mode"] == "append" else "w", encoding="utf-8") as f:
            f.write(args["content"])
        verb = "Added to" if args["mode"] == "append" else "Wrote"
        return f"{verb} {show(p)} ({_size(p.stat().st_size)})."
    if action == "edit_file":
        text = p.read_text(encoding="utf-8", errors="replace")
        n = text.count(args["find"])
        p.write_text(text.replace(args["find"], args["replace"]), encoding="utf-8")
        return f"Changed {n} place{'s' if n != 1 else ''} in {show(p)}."
    if action == "make_folder":
        existed = p.is_dir()
        p.mkdir(parents=True, exist_ok=True)
        return f"{show(p)} {'already exists' if existed else 'created'}."
    if action == "move_path":
        dest = Path(args["to"])
        if _protected(p) or dest.exists():
            return "Not moved: the source is protected or the destination exists."
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dest))
        return f"Moved {show(p)} to {show(dest)}."
    if action == "copy_path":
        dest = Path(args["to"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        if p.is_dir():
            shutil.copytree(p, dest, symlinks=True)
        else:
            shutil.copy2(p, dest)
        return f"Copied {show(p)} to {show(dest)}."
    if action == "delete_path":
        if _protected(p):
            return f"I won't delete {show(p)}."
        return _trash(p)
    raise ValueError(f"unknown action {action}")


# "open my downloads folder", "open ~/projects/x", "show me notes.txt on my desktop"
_OPEN = re.compile(
    r"(?:open|show(?: me)?|pull up|go to)\s+(?:up\s+)?(?:my |the )?"
    r"(?P<p>~/?\S*|/\S+|[\w .-]+?\.\w{1,5}|[\w .-]+?(?=\s+(?:folder|directory))|"
    + "|".join(
        sorted(
            (re.escape(k) for k in _HOME_DIRS if k not in {"home", "applications"}),
            key=len,
            reverse=True,
        )
    )
    + r")(?:\s+(?:folder|directory|file))?"
    r"(?:\s+(?:on|in|from)\s+(?:my |the )?(?P<where>desktop|documents|downloads|projects|pictures|movies|music))?"
    r"(?:\s+in\s+finder)?",
    re.I,
)


_P = r"(?:the |my )?(?:file |folder )?(?P<{}>~\S*|/\S+|[\w~./ -]+?)"
_OPS = [
    (
        "copy_path",
        re.compile(
            r"(?:copy|duplicate)\s+"
            + _P.format("a")
            + r"\s+(?:to|into)\s+"
            + _P.format("b"),
            re.I,
        ),
    ),
    (
        "move_path",
        re.compile(
            r"move\s+" + _P.format("a") + r"\s+(?:to|into)\s+" + _P.format("b"), re.I
        ),
    ),
    (
        "move_path",
        re.compile(
            r"rename\s+" + _P.format("a") + r"\s+(?:to|as)\s+" + _P.format("b"), re.I
        ),
    ),
    (
        "delete_path",
        re.compile(r"(?:delete|trash|remove|bin)\s+" + _P.format("a"), re.I),
    ),
    (
        "make_folder",
        re.compile(
            r"(?:make|create|new)\s+(?:a |new )*(?:folder|directory)\s+(?:called |named )?"
            + _P.format("a"),
            re.I,
        ),
    ),
    (
        "reveal_in_finder",
        re.compile(
            r"(?:reveal|show|find)\s+" + _P.format("a") + r"\s+in\s+finder", re.I
        ),
    ),
]


def _where(raw: str) -> str:
    """'notes.txt on my desktop' -> 'desktop/notes.txt'."""
    m = re.fullmatch(
        r"(.+?)\s+(?:on|in|from)\s+(?:my |the )?(desktop|documents|downloads|projects|pictures|movies|music)",
        raw.strip(),
        re.I,
    )
    return f"{m.group(2)}/{m.group(1)}" if m else raw.strip()


def instant(text: str) -> tuple[str, dict[str, str]] | None:
    """Plain file commands with clear paths -> (tool, args), without the model.

    The source must exist, so ordinary sentences ('remove the ads') fall through to the model."""
    text = text.strip().rstrip(".!?")
    for tool, pat in _OPS:
        m = pat.fullmatch(text)
        if not m:
            continue
        try:
            a = resolve(_where(m.group("a")))
        except PathError:
            return None
        if tool == "make_folder":
            looks_like_path = "/" in m.group("a") or re.search(
                r"\s(?:on|in)\s", m.group("a")
            )
            return (
                (tool, {"path": str(a)})
                if looks_like_path and a.parent.is_dir()
                else None
            )
        if not a.exists():
            return None
        if "b" not in pat.groupindex:
            return tool, {"path": str(a)}
        return tool, {"path": str(a), "to": _where(m.group("b"))}
    m = _OPEN.fullmatch(text)
    if not m:
        return None
    raw = m.group("p").strip()
    if m.group("where"):
        raw = f"{m.group('where')}/{raw}"
    try:
        p = resolve(raw)
    except PathError:
        return None
    return ("open_path", {"path": str(p)}) if p.exists() else None
