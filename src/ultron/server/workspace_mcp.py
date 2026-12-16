"""Workspace MCP server: the coding agent's hands, jailed to one project folder.

TrueForge (the agent harness, see coding_harness.py) only talks to remote MCP
servers, and its own sandbox can't reach the user's folders. So Ultron serves a
tiny streamable-HTTP MCP endpoint on its own localhost server, and TrueForge's
coding agent uses it to list, read, write and edit files and run commands.

Safety:
- Bearer token (random, stored 0600 in ~/.openjarvis/trueforge/) on every call;
  no Origin allowed, so no web page can drive it from a browser.
- The workspace comes from the X-Ultron-Workspace header and must belong to a
  coding job the user approved (coding_harness.allowed_workspace).
- Every path is resolved (symlinks too) and must stay inside the workspace.
- Commands run with cwd = workspace, a scrubbed environment (no API keys) and a
  timeout. A denylist blocks the obviously dangerous (sudo, rm outside the
  folder, pushing, piping downloads into a shell, ...). That is a guard rail,
  not a sandbox: the agent runs as you, inside a folder you chose.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from ultron.server import agent_memory, code_index, coding_harness

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"
MAX_READ = 200_000
MAX_OUTPUT = 12_000
_SKIP = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
}

_DENY = re.compile(
    r"(\bsudo\b|\bsu\s|\bdoas\b|"
    r"\brm\s+(-[a-z]*\s+)*(/|~|\$HOME|\.\.)(\s|/|$)|"  # rm on / ~ $HOME ..
    r"\bmkfs|\bdd\s+if=|:\(\)\s*\{|"  # disks, fork bomb
    r"\b(curl|wget)\b[^|]*\|\s*(ba|z)?sh\b|"  # pipe download to shell
    r"\bgit\s+push\b|\bssh\b|\bscp\b|\brsync\b.*:|"  # leaving the machine
    r"\bp?kill(all)?\b|\bxargs\b[^|;]*\bkill\b|\blaunchctl\b|\bosascript\b|\bdefaults\s+write\b|\bcrontab\b|"
    r"\bchmod\s+-R\s+[0-7]*\s+/|\bchown\b|\bshutdown\b|\breboot\b|\bkillall\b|"
    r"\.ssh\b|\.aws\b|\.openjarvis\b|cloud-keys|\.[\w-]+\.key\b|Keychains)",
    re.I,
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_files",
        "description": "List files and folders in the project (relative paths). Use first to see what exists.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Folder inside the project, default '.'",
                },
                "depth": {
                    "type": "integer",
                    "description": "How deep to list (1-4), default 2",
                },
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "read_file",
        "description": "Read a text file in the project.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file in the project with the full content. Parent folders are created.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "edit_file",
        "description": "Replace one exact snippet in a file. old_text must appear exactly once.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "delete_path",
        "description": "Delete a file or folder inside the project (never the project folder itself).",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "run_command",
        "description": (
            "Run a shell command in the project folder (e.g. 'python3 main.py', 'npm install', "
            "'git init && git add -A && git commit -m init', 'pytest -q'). Returns exit code and output. "
            "Anything it starts is stopped when the command ends, so test a server in ONE command: "
            "'python3 app.py & sleep 2; curl -s localhost:8000'. No sudo, no kill/pkill, no pushes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {
                    "type": "integer",
                    "description": "Seconds, default 120, max 600",
                },
            },
            "required": ["command"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "repo_map",
        "description": "Outline of the project's code: every file with its functions/classes and line numbers. Much cheaper than reading files. Use first on an existing project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Folder to zoom into, default whole project",
                }
            },
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "find_symbol",
        "description": "Where a function/class/variable is defined: file, line, signature and its source. Use instead of reading whole files.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "search_code",
        "description": "Search the project's files for a regex or text; returns file:line:match.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "glob": {
                    "type": "string",
                    "description": "Optional file filter, e.g. '*.py'",
                },
            },
            "required": ["pattern"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "remember",
        "description": (
            "Save a note to your persistent memory so future jobs know it: how to run/test the project, "
            "architecture, decisions, the user's preferences, gotchas you hit. scope 'project' (default) "
            "or 'global'. Reusing a key replaces that note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "key": {
                    "type": "string",
                    "description": "Short stable name, e.g. 'run', 'stack', 'style'",
                },
                "scope": {"type": "string", "enum": ["project", "global"]},
            },
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "recall",
        "description": "Search your persistent memory (this project + global) for notes from earlier jobs.",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "forget",
        "description": "Delete a memory note by its #id (when it is wrong or outdated).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]

_FULL_RUN_DESC = (
    "Run any shell command (cwd = the project folder; absolute paths work anywhere). Full access: "
    "your whole environment, any folder, background processes keep running, network, git push. "
    "Returns exit code and output."
)


def tools() -> list[dict[str, Any]]:
    """Tool list for the current mode (run_command's text differs under full access)."""
    if not coding_harness.full_access():
        return TOOLS
    out = []
    for t in TOOLS:
        if t["name"] == "run_command":
            t = {**t, "description": _FULL_RUN_DESC}
            t["inputSchema"] = {
                **t["inputSchema"],
                "properties": {
                    **t["inputSchema"]["properties"],
                    "timeout": {
                        "type": "integer",
                        "description": "Seconds, default 300, max 3600",
                    },
                },
            }
        elif t["name"] in {
            "read_file",
            "write_file",
            "edit_file",
            "delete_path",
            "list_files",
        }:
            t = {
                **t,
                "description": t["description"]
                + " Absolute paths (anywhere on the Mac) are allowed.",
            }
        out.append(t)
    return out


class ToolError(Exception):
    """A tool failure reported to the model (isError), not a protocol error."""


def _inside(root: Path, rel: str) -> Path:
    rel = (rel or ".").strip()
    parts = Path(rel).parts
    # Small models often prefix the project's own name ("snake/main.py") even
    # though they're already inside it. Drop it unless such a subfolder exists.
    if parts and parts[0] == root.name and not (root / root.name).exists():
        rel = str(Path(*parts[1:])) if len(parts) > 1 else "."
    p = Path(rel).expanduser()
    p = (p if p.is_absolute() else root / p).resolve()
    if coding_harness.full_access():
        return p
    if p != root and not p.is_relative_to(root):
        raise ToolError(f"'{rel}' is outside the project folder")
    return p


def _show(root: Path, p: Path) -> str:
    if p == root:
        return "."
    return str(p.relative_to(root)) if p.is_relative_to(root) else str(p)


def _list(root: Path, path: str = ".", depth: int = 2) -> str:
    base = _inside(root, path)
    if not base.is_dir():
        raise ToolError(f"{path} is not a folder")
    depth = max(1, min(int(depth or 2), 4))
    out: list[str] = []

    def walk(d: Path, level: int) -> None:
        try:
            items = sorted(d.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
        except OSError:
            return
        for it in items:
            if it.name in _SKIP or it.name == ".DS_Store":
                continue
            out.append(
                ("  " * (level - 1)) + _show(root, it) + ("/" if it.is_dir() else "")
            )
            if len(out) > 400:
                return
            if it.is_dir() and level < depth:
                walk(it, level + 1)

    walk(base, 1)
    return "\n".join(out) or "(empty folder)"


def _read(root: Path, path: str) -> str:
    p = _inside(root, path)
    if not p.is_file():
        raise ToolError(f"{path} does not exist")
    data = p.read_bytes()[:MAX_READ]
    if b"\x00" in data[:4096]:
        raise ToolError(f"{path} is a binary file")
    return data.decode("utf-8", errors="replace")


def _write(root: Path, path: str, content: str) -> str:
    p = _inside(root, path)
    if p == root:
        raise ToolError("Give a file path, not the folder")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"Wrote {_show(root, p)} ({len(content.encode())} bytes)"


def _edit(root: Path, path: str, old_text: str, new_text: str) -> str:
    p = _inside(root, path)
    text = _read(root, path)
    n = text.count(old_text) if old_text else 0
    if n != 1:
        raise ToolError(
            f"old_text found {n} times in {path}; it must match exactly once"
        )
    p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8")
    return f"Edited {_show(root, p)}"


def _delete(root: Path, path: str) -> str:
    p = _inside(root, path)
    home = Path.home().resolve()
    if p in {Path("/"), home} or (p == root and not coding_harness.full_access()):
        raise ToolError(f"Refusing to delete {p} itself")
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.exists() or p.is_symlink():
        p.unlink()
    else:
        raise ToolError(f"{path} does not exist")
    return f"Deleted {_show(root, p)}"


def _clean_env(root: Path) -> dict[str, str]:
    home = str(Path.home())
    path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    extra = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        f"{home}/.cargo/bin",
        f"{home}/.npm-global/bin",
    ]
    return {
        "PATH": ":".join(extra + [path]),
        "HOME": home,
        "USER": os.environ.get("USER", ""),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": "dumb",
        "PWD": str(root),
        "CI": "1",  # npm/yarn etc. stay non-interactive
        "GIT_TERMINAL_PROMPT": "0",
    }


_SECRETS = [
    ".ssh",
    ".aws",
    ".gnupg",
    ".openjarvis",
    ".config/gh",
    ".netrc",
    ".git-credentials",
    "Library/Keychains",
    ".docker/config.json",
    ".kube",
]
_CACHES = [
    ".npm",
    ".cache",
    "Library/Caches",
    ".cargo",
    ".rustup",
    ".bun",
    ".pnpm-store",
    ".yarn",
    "go",
    ".gradle",
    ".m2",
    "Library/pnpm",
    ".local/share/uv",
    ".deno",
]


def _reserved_ports() -> list[int]:
    """Ultron's own services: the agent must not drive them (e.g. approve a held action)."""
    ports = {
        int(os.environ.get("ULTRON_API_PORT", "8000")),
        coding_harness.port(),
        20128,
        11434,
    }
    ports.update(range(5173, 5183))  # HUD
    return sorted(ports)


def _sb(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(root: Path) -> str:
    """macOS Seatbelt profile: writes only in the project (+ caches/tmp), no secret
    reads, no connections to Ultron's local services. Kernel-enforced."""
    home = str(Path.home().resolve())
    repo_env = str(Path(__file__).resolve().parents[3] / ".env")
    writable = [str(root), "/private/tmp", "/private/var/folders", "/dev"] + [
        f"{home}/{c}" for c in _CACHES
    ]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network-outbound "
        + " ".join(f'(remote ip "localhost:{p}")' for p in _reserved_ports())
        + ")",
        f'(deny file-write* (subpath {_sb(home)}) (subpath "/Applications") (subpath "/Library"))',
        "(allow file-write* " + " ".join(f"(subpath {_sb(w)})" for w in writable) + ")",
        "(deny file-read* "
        + " ".join(f"(subpath {_sb(home + '/' + x)})" for x in _SECRETS)
        + f" (literal {_sb(repo_env)})"
        + f' (regex #"^{re.escape(home)}/\\.[^/]+\\.key$"))',
    ]
    return "\n".join(lines)


def _argv(root: Path, command: str) -> list[str]:
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        return [
            "/usr/bin/sandbox-exec",
            "-p",
            sandbox_profile(root),
            "/bin/bash",
            "-c",
            command,
        ]
    return ["/bin/bash", "-c", command]  # elsewhere: cwd + denylist + clean env only


def _full_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = _clean_env(root)["PATH"]
    env.update(
        {"PWD": str(root), "CI": "1", "GIT_TERMINAL_PROMPT": "0", "TERM": "dumb"}
    )
    return env


def _run(root: Path, command: str, timeout: int = 120) -> str:
    command = (command or "").strip()
    if not command:
        raise ToolError("Empty command")
    full = coding_harness.full_access()
    if not full and (
        _DENY.search(command)
        or re.search(
            r"(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])\s*:\s*("
            + "|".join(map(str, _reserved_ports()))
            + r")\b",
            command,
        )
    ):
        raise ToolError(
            "That command is blocked by Ultron's safety rules (outside the project or risky)"
        )
    timeout = max(5, min(int(timeout or (300 if full else 120)), 3600 if full else 600))
    # Own process group + output to a file (not pipes): background children
    # ("python3 app.py &") can't hang the call, and the whole group is killed
    # when the command ends, so nothing the agent starts outlives the call.
    with tempfile.TemporaryFile() as out_f:
        proc = subprocess.Popen(  # noqa: S603 -- the agent's shell, jailed by cwd/denylist; user approved the job
            ["/bin/bash", "-c", command] if full else _argv(root, command),
            cwd=root,
            env=_full_env(root) if full else _clean_env(root),
            stdout=out_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        timed_out = False
        try:
            code = proc.wait(timeout=timeout)
            note = ""
        except subprocess.TimeoutExpired:
            code, note, timed_out = -1, f"\n[timed out after {timeout}s]", True
        finally:
            # Restricted: nothing the agent starts outlives the call. Full
            # access: background servers keep running; only a hung command dies.
            if timed_out or not full:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            proc.wait()
        out_f.seek(0)
        out = out_f.read().decode("utf-8", errors="replace") + note
    if len(out) > MAX_OUTPUT:
        out = "[...output trimmed...]\n" + out[-MAX_OUTPUT:]
    return f"exit code {code}\n{out.strip()}"


def call_tool(root: Path, name: str, args: dict[str, Any]) -> str:
    if name == "list_files":
        return _list(root, args.get("path", "."), args.get("depth", 2))
    if name == "read_file":
        return _read(root, args.get("path", ""))
    if name == "write_file":
        return _write(root, args.get("path", ""), str(args.get("content", "")))
    if name == "edit_file":
        return _edit(
            root,
            args.get("path", ""),
            str(args.get("old_text", "")),
            str(args.get("new_text", "")),
        )
    if name == "delete_path":
        return _delete(root, args.get("path", ""))
    if name == "run_command":
        return _run(root, args.get("command", ""), args.get("timeout"))
    if name == "repo_map":
        return code_index.repo_map(root, str(args.get("path", "") or ""))
    if name == "find_symbol":
        return code_index.find_symbol(root, str(args.get("name", "")))
    if name == "search_code":
        return code_index.search_code(
            root, str(args.get("pattern", "")), str(args.get("glob", "") or "")
        )
    if name == "remember":
        scope = (
            agent_memory.GLOBAL
            if args.get("scope") == "global"
            else agent_memory.scope_for(root)
        )
        try:
            nid = agent_memory.remember(
                scope, str(args.get("text", "")), args.get("key")
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return f"Saved note #{nid} ({'global' if scope == agent_memory.GLOBAL else 'project'})."
    if name == "recall":
        notes = agent_memory.recall(
            str(args.get("query", "")),
            [agent_memory.scope_for(root), agent_memory.GLOBAL],
        )
        return (
            "\n".join(
                f"#{n['id']} [{'global' if n['scope'] == agent_memory.GLOBAL else n['kind']}] "
                f"{(n['key'] + ': ') if n['key'] else ''}{n['text']}"
                for n in notes
            )
            or "No notes yet."
        )
    if name == "forget":
        return (
            "Deleted."
            if agent_memory.forget(int(args.get("id", 0)))
            else "No such note."
        )
    raise ToolError(f"Unknown tool {name}")


# -- HTTP (streamable-HTTP MCP, JSON responses only) --------------------------------

workspace_router = APIRouter()
MCP_PATH = "/v1/ultron/code/mcp"


def _auth(request: Request) -> Path:
    if request.headers.get("origin") is not None:
        raise HTTPException(status_code=403, detail="Browsers may not call this")
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host not in {"127.0.0.1", "localhost"}:
        raise HTTPException(status_code=403, detail="Host not allowed")
    got = request.headers.get("authorization", "")
    want = "Bearer " + coding_harness.mcp_token()
    if not hmac.compare_digest(got.encode(), want.encode()):
        raise HTTPException(status_code=401, detail="Bad token")
    root = coding_harness.allowed_workspace(
        request.headers.get("x-ultron-workspace", "")
    )
    if root is None:
        raise HTTPException(
            status_code=403, detail="Workspace is not part of an approved coding job"
        )
    return root


def _rpc_result(id_: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def _rpc_error(id_: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


_ARG_ALIASES = {
    "file_path": "path",
    "filepath": "path",
    "filename": "path",
    "file": "path",
    "contents": "content",
    "text": "content",
    "code": "content",
    "cmd": "command",
    "old": "old_text",
    "new": "new_text",
    "old_string": "old_text",
    "new_string": "new_text",
}


def _unwrap(args: Any) -> dict[str, Any]:
    """Tolerate what small models send: JSON strings, {"input": "..."} wrappers, aliases."""
    for _ in range(3):
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return {}
        elif (
            isinstance(args, dict)
            and set(args) <= {"input", "arguments", "args"}
            and args
        ):
            args = next(iter(args.values()))
        else:
            break
    if not isinstance(args, dict):
        return {}
    return {_ARG_ALIASES.get(k, k): v for k, v in args.items()}


def _handle(root: Path, msg: dict[str, Any]) -> dict[str, Any] | None:
    method, id_ = msg.get("method"), msg.get("id")
    if id_ is None:  # notification (e.g. notifications/initialized)
        return None
    if method == "initialize":
        return _rpc_result(
            id_,
            {
                "protocolVersion": (msg.get("params") or {}).get(
                    "protocolVersion", PROTOCOL_VERSION
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ultron-workspace", "version": "1.0.0"},
                "instructions": f"All paths are relative to the project folder {root.name}/.",
            },
        )
    if method == "ping":
        return _rpc_result(id_, {})
    if method == "tools/list":
        return _rpc_result(id_, {"tools": tools()})
    if method == "tools/call":
        params = msg.get("params") or {}
        name, args = params.get("name", ""), _unwrap(params.get("arguments"))
        coding_harness.record_tool(root, name, args)
        if coding_harness.repeating(root, name, args):
            text = (
                "You already made this exact call several times and got the same result. "
                "Do not repeat it. If the task is done, stop calling tools and write your final "
                "summary now; otherwise do the next different step."
            )
            coding_harness.record_tool_result(root, name, text, True)
            return _rpc_result(
                id_, {"content": [{"type": "text", "text": text}], "isError": True}
            )
        try:
            text, err = call_tool(root, name, args), False
        except ToolError as exc:
            text, err = str(exc), True
        except Exception as exc:  # report, don't crash the agent loop
            logger.warning("workspace tool %s failed: %s", name, exc)
            text, err = f"{type(exc).__name__}: {exc}", True
        coding_harness.record_tool_result(root, name, text, err)
        return _rpc_result(
            id_, {"content": [{"type": "text", "text": text}], "isError": err}
        )
    return _rpc_error(id_, -32601, f"Method not found: {method}")


@workspace_router.post(MCP_PATH)
async def workspace_mcp(request: Request) -> Response:
    root = _auth(request)
    try:
        body = json.loads(await request.body())
    except ValueError:
        return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)
    import asyncio

    if isinstance(body, list):
        out = [
            r
            for m in body
            if (r := await asyncio.to_thread(_handle, root, m)) is not None
        ]
        return JSONResponse(out) if out else Response(status_code=202)
    res = await asyncio.to_thread(_handle, root, body)
    return JSONResponse(res) if res is not None else Response(status_code=202)


@workspace_router.get(MCP_PATH)
@workspace_router.delete(MCP_PATH)
def workspace_mcp_no_stream() -> Response:
    # Stateless server: no server-initiated stream, no sessions to end.
    return Response(status_code=405, headers={"Allow": "POST"})
