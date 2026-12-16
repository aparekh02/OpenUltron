"""Symbol index for the coding agent: a map of the code, not the whole code.

Small models waste most of their context reading files to find one function.
This keeps a per-project index of definitions (functions, classes, methods,
exports, ...) with file, line, signature and the first docstring line, kept in
sync by file mtime. The agent asks for:

- repo_map:     a compact outline of the project (files -> symbols)
- find_symbol:  where something is defined, with its signature and source
- search_code:  text/regex search (ripgrep when installed, else Python)

Python uses the real `ast`; other languages use per-language regexes. Stored in
SQLite next to the agent memory.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any

from ultron.server import agent_memory

_LOCK = threading.Lock()
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
    ".mypy_cache",
    ".pytest_cache",
    "target",
    ".gradle",
    "Pods",
    ".build",
    ".turbo",
    "coverage",
}
MAX_FILE = 400_000
MAX_FILES = 5000

_LANG = {
    ".py": "python",
    ".js": "js",
    ".jsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".ts": "js",
    ".tsx": "js",
    ".go": "go",
    ".rs": "rust",
    ".swift": "swift",
    ".java": "java",
    ".kt": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "c",
    ".cpp": "c",
    ".hpp": "c",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "shell",
    ".html": "html",
    ".css": "css",
    ".scss": "css",
    ".sql": "sql",
    ".lua": "lua",
}
_PATTERNS: dict[str, list[tuple[str, re.Pattern[str]]]] = {
    "js": [
        (
            "function",
            re.compile(
                r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)\s*(\([^)]*\))?"
            ),
        ),
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+(\w+)")),
        (
            "const",
            re.compile(
                r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>"
            ),
        ),
        ("interface", re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+(\w+)")),
        (
            "method",
            re.compile(
                r"^\s{2,}(?:async\s+)?(?!if\b|for\b|while\b|switch\b|return\b|catch\b)(\w+)\s*(\([^)]*\))\s*\{"
            ),
        ),
    ],
    "go": [
        ("func", re.compile(r"^func\s+(?:\([^)]*\)\s*)?(\w+)\s*(\([^)]*\))")),
        ("type", re.compile(r"^type\s+(\w+)\s+")),
    ],
    "rust": [
        (
            "fn",
            re.compile(
                r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(\w+)\s*(<[^>]*>)?\s*(\([^)]*\))?"
            ),
        ),
        ("type", re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl)\s+(\w+)")),
    ],
    "swift": [
        (
            "func",
            re.compile(
                r"^\s*(?:@\w+\s+)*(?:public |private |internal |fileprivate |open |static |override |final )*func\s+(\w+)\s*(\([^)]*\))?"
            ),
        ),
        (
            "type",
            re.compile(
                r"^\s*(?:public |private |final |open )*(?:class|struct|enum|protocol|extension|actor)\s+(\w+)"
            ),
        ),
    ],
    "java": [
        (
            "class",
            re.compile(
                r"^\s*(?:public |private |protected |abstract |final |static |data |open )*(?:class|interface|enum|object|record)\s+(\w+)"
            ),
        ),
        (
            "method",
            re.compile(
                r"^\s*(?:public |private |protected |static |final |override |suspend )+[\w<>\[\], ]*?\b(\w+)\s*(\([^)]*\))\s*[{:=]?"
            ),
        ),
    ],
    "c": [
        (
            "func",
            re.compile(
                r"^(?!\s*(?:if|for|while|switch|return)\b)[\w\*\s:&<>]+?\b(\w+)\s*(\([^;{)]*\))\s*\{?\s*$"
            ),
        ),
        ("type", re.compile(r"^\s*(?:typedef\s+)?(?:struct|class|enum|union)\s+(\w+)")),
    ],
    "ruby": [
        ("def", re.compile(r"^\s*def\s+([\w.?!]+)\s*(\([^)]*\))?")),
        ("class", re.compile(r"^\s*(?:class|module)\s+([\w:]+)")),
    ],
    "php": [
        (
            "function",
            re.compile(
                r"^\s*(?:public |private |protected |static )*function\s+(\w+)\s*(\([^)]*\))"
            ),
        ),
        (
            "class",
            re.compile(r"^\s*(?:abstract |final )?(?:class|interface|trait)\s+(\w+)"),
        ),
    ],
    "shell": [("function", re.compile(r"^\s*(?:function\s+)?([\w-]+)\s*\(\)\s*\{"))],
    "lua": [
        ("function", re.compile(r"^\s*(?:local\s+)?function\s+([\w.:]+)\s*(\([^)]*\))"))
    ],
    "sql": [
        (
            "table",
            re.compile(
                r"(?i)^\s*create\s+(?:table|view|function|procedure)\s+(?:if not exists\s+)?([\w.\"]+)"
            ),
        )
    ],
    "html": [
        ("id", re.compile(r"""\bid=["']([\w-]+)["']""")),
        ("script", re.compile(r"^\s*(?:async\s+)?function\s+(\w+)\s*(\([^)]*\))")),
    ],
    "css": [("rule", re.compile(r"^\s*([.#][\w-]+(?:[\s>+~,.#:\w-]*)?)\s*\{"))],
}


def _conn() -> sqlite3.Connection:
    p = agent_memory._db_path().with_name("code_index.db")
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (root TEXT, path TEXT, mtime REAL, lines INTEGER,
                                          PRIMARY KEY (root, path));
        CREATE TABLE IF NOT EXISTS symbols (root TEXT, path TEXT, name TEXT, kind TEXT, line INTEGER,
                                            end_line INTEGER, signature TEXT, doc TEXT, parent TEXT);
        CREATE INDEX IF NOT EXISTS sym_name ON symbols(root, name);
        CREATE INDEX IF NOT EXISTS sym_path ON symbols(root, path);
        """
    )
    return c


def _python_symbols(src: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return out

    def sig(node: ast.AST) -> str:
        try:
            return "(" + ast.unparse(node.args) + ")"  # type: ignore[attr-defined]
        except Exception:
            return "()"

    def walk(nodes: list[ast.stmt], parent: str = "") -> None:
        for n in nodes:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = (
                    "class"
                    if isinstance(n, ast.ClassDef)
                    else ("method" if parent else "function")
                )
                doc = (ast.get_docstring(n) or "").strip().splitlines()
                out.append(
                    {
                        "name": n.name,
                        "kind": kind,
                        "line": n.lineno,
                        "end_line": getattr(n, "end_lineno", n.lineno),
                        "signature": "" if kind == "class" else sig(n),
                        "doc": doc[0][:160] if doc else "",
                        "parent": parent,
                    }
                )
                if isinstance(n, ast.ClassDef):
                    walk(n.body, n.name)
            elif isinstance(n, ast.Assign) and not parent:
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id.isupper():
                        out.append(
                            {
                                "name": t.id,
                                "kind": "const",
                                "line": n.lineno,
                                "end_line": n.lineno,
                                "signature": "",
                                "doc": "",
                                "parent": "",
                            }
                        )

    walk(tree.body)
    return out


def _regex_symbols(lang: str, src: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pats = _PATTERNS.get(lang, [])
    for i, line in enumerate(src.splitlines(), 1):
        if len(line) > 400:
            continue
        for kind, pat in pats:
            m = pat.search(line)
            if m:
                groups = [g for g in m.groups() if g]
                name = groups[0] if groups else line.strip()[:60]
                sig = next((g for g in groups[1:] if g.startswith("(")), "")
                out.append(
                    {
                        "name": name,
                        "kind": kind,
                        "line": i,
                        "end_line": i,
                        "signature": sig[:160],
                        "doc": "",
                        "parent": "",
                    }
                )
                break
    return out


def symbols_of(path: Path) -> tuple[list[dict[str, Any]], int]:
    lang = _LANG.get(path.suffix.lower())
    if not lang:
        return [], 0
    try:
        data = path.read_bytes()[:MAX_FILE]
    except OSError:
        return [], 0
    if b"\x00" in data[:4096]:
        return [], 0
    src = data.decode("utf-8", errors="replace")
    syms = _python_symbols(src) if lang == "python" else _regex_symbols(lang, src)
    return syms, src.count("\n") + 1


def _iter_files(root: Path):
    n = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
        )
        for f in sorted(files):
            p = Path(dirpath) / f
            if p.suffix.lower() in _LANG:
                n += 1
                if n > MAX_FILES:
                    return
                yield p


def refresh(root: Path) -> dict[str, int]:
    """Re-index files whose mtime changed; drop deleted ones. Cheap when nothing changed."""
    root = root.resolve()
    rk = str(root)
    stats = {"indexed": 0, "unchanged": 0, "removed": 0}
    with _LOCK, _conn() as c:
        known = {
            r["path"]: r["mtime"]
            for r in c.execute("SELECT path, mtime FROM files WHERE root=?", (rk,))
        }
        seen = set()
        for p in _iter_files(root):
            rel = str(p.relative_to(root))
            seen.add(rel)
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if known.get(rel) == mt:
                stats["unchanged"] += 1
                continue
            syms, lines = symbols_of(p)
            c.execute("DELETE FROM symbols WHERE root=? AND path=?", (rk, rel))
            c.executemany(
                "INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (
                        rk,
                        rel,
                        s["name"],
                        s["kind"],
                        s["line"],
                        s["end_line"],
                        s["signature"],
                        s["doc"],
                        s["parent"],
                    )
                    for s in syms
                ],
            )
            c.execute(
                "INSERT OR REPLACE INTO files VALUES (?,?,?,?)", (rk, rel, mt, lines)
            )
            stats["indexed"] += 1
        for rel in set(known) - seen:
            c.execute("DELETE FROM symbols WHERE root=? AND path=?", (rk, rel))
            c.execute("DELETE FROM files WHERE root=? AND path=?", (rk, rel))
            stats["removed"] += 1
    return stats


def repo_map(root: Path, path: str = "", max_lines: int = 160) -> str:
    """Outline: each file with its line count and its definitions."""
    root = root.resolve()
    refresh(root)
    prefix = path.strip("./") if path and path not in {".", "./"} else ""
    with _LOCK, _conn() as c:
        files = c.execute(
            "SELECT path, lines FROM files WHERE root=? AND path LIKE ? ORDER BY path",
            (str(root), prefix + "%"),
        ).fetchall()
        out: list[str] = []
        for f in files:
            out.append(f"{f['path']} ({f['lines']} lines)")
            syms = c.execute(
                "SELECT name, kind, line, signature, parent FROM symbols WHERE root=? AND path=? ORDER BY line",
                (str(root), f["path"]),
            ).fetchall()
            for s in syms[:40]:
                ind = "    " if s["parent"] else "  "
                out.append(
                    f"{ind}{s['kind']} {s['name']}{s['signature'] or ''}  :{s['line']}"
                )
            if len(syms) > 40:
                out.append(f"  ... {len(syms) - 40} more")
            if len(out) >= max_lines:
                out.append("... (truncated; pass path= to zoom into a folder)")
                break
    return "\n".join(out) or "(no source files yet)"


def find_symbol(root: Path, name: str, limit: int = 8, with_source: bool = True) -> str:
    root = root.resolve()
    refresh(root)
    name = (name or "").strip()
    if not name:
        return "Give a symbol name."
    with _LOCK, _conn() as c:
        rows = c.execute(
            "SELECT * FROM symbols WHERE root=? AND name=? ORDER BY path, line LIMIT ?",
            (str(root), name, limit),
        ).fetchall()
        if not rows:
            rows = c.execute(
                "SELECT * FROM symbols WHERE root=? AND name LIKE ? ORDER BY length(name), path LIMIT ?",
                (str(root), f"%{name}%", limit),
            ).fetchall()
    if not rows:
        return f"No definition named {name!r}. Try search_code."
    out = []
    for r in rows:
        head = f"{r['path']}:{r['line']}  {r['kind']} {r['parent'] + '.' if r['parent'] else ''}{r['name']}{r['signature'] or ''}"
        if r["doc"]:
            head += f"  — {r['doc']}"
        out.append(head)
        if with_source and len(rows) <= 3:
            try:
                lines = (root / r["path"]).read_text(errors="replace").splitlines()
                end = min(
                    max(r["end_line"], r["line"] + 25), r["line"] + 80, len(lines)
                )
                body = "\n".join(
                    f"{i:5}  {lines[i - 1]}" for i in range(r["line"], end + 1)
                )
                out.append(body)
            except OSError:
                pass
    return "\n".join(out)


def search_code(root: Path, pattern: str, glob: str = "", limit: int = 60) -> str:
    """Regex search across the project. ripgrep when available, Python otherwise."""
    root = root.resolve()
    if not pattern:
        return "Give a pattern."
    rg = shutil.which("rg")
    if rg and Path(rg).is_file():
        cmd = [
            rg,
            "-n",
            "--no-heading",
            "--color=never",
            "-m",
            "20",
            "--max-columns",
            "200",
        ]
        if glob:
            cmd += ["-g", glob]
        cmd += ["-e", pattern, "."]
        try:
            r = subprocess.run(
                cmd, cwd=root, capture_output=True, text=True, timeout=20
            )  # noqa: S603
            lines = r.stdout.splitlines()
            return (
                "\n".join(lines[:limit])
                + (f"\n... {len(lines) - limit} more" if len(lines) > limit else "")
                or "No matches."
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        rx = re.compile(pattern)
    except re.error:
        rx = re.compile(re.escape(pattern))
    hits: list[str] = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            p = Path(dirpath) / f
            if glob and not p.match(glob):
                continue
            try:
                if p.stat().st_size > MAX_FILE:
                    continue
                text = p.read_text(errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(root)}:{i}:{line.strip()[:200]}")
                    if len(hits) >= limit:
                        return "\n".join(hits) + "\n... (limit reached)"
    return "\n".join(hits) or "No matches."
