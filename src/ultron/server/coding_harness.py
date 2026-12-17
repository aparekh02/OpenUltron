"""Coding jobs: Ultron hands "build X in folder Y" to a TrueForge agent.

TrueForge (github.com/truefoundry/trueforge, MIT) is the agent harness: it runs
the model <-> tool loop, context management and session history. Ultron:

1. starts TrueForge locally (``npx @truefoundry/trueforge``, 127.0.0.1 only,
   SQLite under ~/.openjarvis/trueforge/),
2. registers the model (the same Ollama as Ultron's local brain, via its
   OpenAI-compatible /v1 endpoint, unless ULTRON_CODE_* points elsewhere) and
   Ultron's workspace MCP server (workspace_mcp.py) as the agent's only tools,
3. runs each job as a TrueForge session turn and streams progress into a job
   record the popup / HUD can show. One session per folder, so "now add a dark
   mode" continues where the last job left off.

Jobs only start after the user said yes (coding.py), and the workspace MCP
server only accepts folders of jobs that are running right now.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ultron.core.paths import get_config_dir

logger = logging.getLogger(__name__)

TRUEFORGE_PKG = "@truefoundry/trueforge@0.189.0"
PROVIDER = "ultron-local"
MODEL_NAME = "coder"
MCP_NAME = "ultron-workspace"

_DIR = get_config_dir() / "trueforge"
_LOCK = threading.RLock()
_PROC: subprocess.Popen | None = None
_READY = False
_JOBS: dict[str, dict[str, Any]] = {}
_ORDER: deque[str] = deque(maxlen=30)
_ACTIVE: dict[Path, str] = {}  # workspace -> running job id

_COMMON = """
Your memory and code map (use them, they save you work):
- Notes from earlier jobs and the code outline are already in the task message.
- repo_map / find_symbol / search_code: find code instead of reading whole files.
- remember: save what the next job should know (how to run/test, stack, decisions, gotchas, user preferences).
  Keys like 'run', 'stack', 'style' replace older notes. recall searches memory; forget deletes a wrong note.

How to work:
1. Existing project: check the notes and repo_map first, then find_symbol / read_file only what you need.
2. Plan briefly, then build it for real: complete, working files, never placeholders or "TODO" stubs.
3. Verify: run it or its tests (python3 main.py, node index.js, npm test, pytest -q) and fix errors until it works.
4. Keep a short README.md with how to run it.
5. Before finishing, remember the key facts (at least how to run it) for next time.
6. Commit your work with git with a clear message.
7. Finish with a 2-4 sentence summary: what you built, the files, and how to run it.
Don't ask questions - make sensible choices and state them in the summary."""

INSTRUCTIONS = (
    """You are Ultron's coding agent. You build software in ONE project folder using your tools
(files, shell, code map, memory). All paths are relative to the project folder.
Web pages (HTML/CSS/JS) don't need a server: just write the files. Ports 8000, 8790 and 5173-5182
belong to Ultron; never use them. Stay inside the project folder; no sudo; never git push."""
    + _COMMON
)

INSTRUCTIONS_FULL = (
    """You are Ultron's coding agent with FULL ACCESS to the user's Mac, granted by the user.
The project folder is your working directory, but you may read, write and run anything anywhere
(absolute paths work), use the network, install packages, start long-running servers, and git push
when the task calls for it. Ultron itself runs on port 8000 and TrueForge on 8790: don't bind those."""
    + _COMMON
)


def full_access() -> bool:
    """ULTRON_CODE_FULL_ACCESS=1: no folder jail, sandbox, denylist, confirmation or caps."""
    return os.environ.get("ULTRON_CODE_FULL_ACCESS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# -- settings ---------------------------------------------------------------------


def port() -> int:
    return int(os.environ.get("ULTRON_TRUEFORGE_PORT", "8790"))


def base() -> str:
    return f"http://127.0.0.1:{port()}"


def ultron_port() -> int:
    return int(os.environ.get("ULTRON_API_PORT", "8000"))


def engine() -> str:
    """'forge' (default): Ultron's plan/write/check/fix pipeline, built for small models.
    'trueforge': the open-ended TrueForge agent loop (for big models)."""
    e = os.environ.get("ULTRON_CODE_ENGINE", "forge").strip().lower()
    return e if e in {"forge", "trueforge"} else "forge"


def code_root() -> Path:
    return Path(os.environ.get("ULTRON_CODE_ROOT", "~/projects")).expanduser()


def model_settings() -> tuple[str, str, str]:
    """(base_url, api_key, model_id) for the coding model."""
    url = os.environ.get("ULTRON_CODE_BASE_URL", "").strip()
    if not url:
        url = (
            os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/") + "/v1"
        )
    key = os.environ.get("ULTRON_CODE_API_KEY", "").strip() or "ollama"
    model = (
        os.environ.get("ULTRON_CODE_MODEL", "").strip()
        or os.environ.get("OMNIROUTE_LOCAL_FALLBACK", "").strip()
        or "qwen3.5:2b"
    )
    return url.rstrip("/"), key, model


def is_local_model() -> bool:
    host = (urlparse(model_settings()[0]).hostname or "").lower()
    return not os.environ.get("ULTRON_CODE_BASE_URL") or host in {
        "127.0.0.1",
        "localhost",
    }


def mcp_token() -> str:
    """Shared secret between TrueForge and the workspace MCP endpoint (0600 file)."""
    p = _DIR / "mcp-token"
    with _LOCK:
        if p.exists():
            tok = p.read_text().strip()
            if len(tok) >= 32:
                return tok
        _DIR.mkdir(parents=True, exist_ok=True)
        tok = secrets.token_urlsafe(32)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok)
        return tok


# -- folders ------------------------------------------------------------------------


class FolderError(ValueError):
    pass


def resolve_folder(text: str) -> Path:
    """'~/projects/foo', 'projects/foo', '/Users/me/x' or just 'foo' (-> ULTRON_CODE_ROOT/foo).

    Must be inside the home folder, not the home folder itself, and not a
    hidden or system folder (~/.ssh, ~/Library, ...).
    """
    raw = (text or "").strip().strip("'\"")
    if not raw:
        raise FolderError("Which folder should I build it in?")
    home = Path.home().resolve()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (home / p) if "/" in raw else (code_root() / raw)
    p = p.resolve()
    if full_access():
        if p in {Path("/"), home}:
            raise FolderError("Pick a project folder, not / or your whole home folder.")
        return p
    if p == home or not p.is_relative_to(home):
        raise FolderError("I only build inside a folder in your home directory.")
    parts = p.relative_to(home).parts
    if any(s.startswith(".") for s in parts) or parts[0] in {"Library", "Applications"}:
        raise FolderError(
            "That's a hidden or system folder; pick a normal project folder."
        )
    return p


def pretty(p: Path) -> str:
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def allowed_workspace(header: str) -> Path | None:
    if not header:
        return None
    try:
        p = Path(header).resolve()
    except (OSError, ValueError):
        return None
    with _LOCK:
        return p if p in _ACTIVE else None


# -- TrueForge process + setup ------------------------------------------------------


def _alive() -> bool:
    try:
        return (
            httpx.get(
                base() + "/api/v1/settings/model-providers", timeout=2
            ).status_code
            == 200
        )
    except httpx.HTTPError:
        return False


def _npx() -> str:
    found = shutil.which("npx")
    if found:
        return found
    for c in (
        "/opt/homebrew/bin/npx",
        "/usr/local/bin/npx",
        str(Path.home() / ".npm-global/bin/npx"),
    ):
        if Path(c).exists():
            return c
    raise RuntimeError("Node.js (npx) is not installed; TrueForge needs Node 22.14+.")


def ensure_trueforge(timeout: float = 240) -> None:
    """Start TrueForge if it isn't running, then (re)register model + tools."""
    global _PROC, _READY
    with _LOCK:
        if not _alive():
            _DIR.mkdir(parents=True, exist_ok=True)
            url = model_settings()[0]
            hosts = sorted(
                {"127.0.0.1", "localhost", urlparse(url).hostname or "localhost"}
            )
            env = {
                **os.environ,
                "HOST": "127.0.0.1",
                "PORT": str(port()),
                "SQLITE_PATH": str(_DIR / "db.sqlite"),
                "OUTBOUND_URL_ALLOWED_HOSTS": json.dumps(hosts),
                "MODEL_HTTP_HEADERS_TIMEOUT_MS": "180000",
                "MODEL_HTTP_BODY_TIMEOUT_MS": "900000",
                "PATH": os.pathsep.join(
                    [
                        "/opt/homebrew/bin",
                        "/usr/local/bin",
                        str(Path.home() / ".npm-global/bin"),
                    ]
                    + [os.environ.get("PATH", "")]
                ),
            }
            log = open(_DIR / "trueforge.log", "ab")  # noqa: SIM115 -- lives with the child
            logger.warning("Starting TrueForge on 127.0.0.1:%d", port())
            _PROC = subprocess.Popen(  # noqa: S603 -- pinned package, local only
                [_npx(), "-y", TRUEFORGE_PKG, "--port", str(port())],
                cwd=_DIR,
                env=env,
                stdout=log,
                stderr=log,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            _READY = False
            end = time.time() + timeout
            while not _alive():
                if _PROC.poll() is not None:
                    raise RuntimeError(
                        f"TrueForge exited; see {_DIR / 'trueforge.log'}"
                    )
                if time.time() > end:
                    raise RuntimeError("TrueForge did not start in time")
                time.sleep(1.5)
        if not _READY:
            _setup()
            _READY = True


def _setup() -> None:
    url, key, model = model_settings()
    provider = {
        "manifest": {
            "type": "custom",
            "name": PROVIDER,
            "base_url": url,
            "auth": {"api_key": key},
            "models": [
                {
                    "name": MODEL_NAME,
                    "model_id": model,
                    "properties": {
                        "context_length": int(
                            os.environ.get("ULTRON_NUM_CTX", "16384")
                        ),
                        "max_output_tokens": 8192,
                    },
                }
            ],
        }
    }
    mcp = {
        "manifest": {
            "type": "remote",
            "name": MCP_NAME,
            "url": f"http://127.0.0.1:{ultron_port()}/v1/ultron/code/mcp",
            "description": "Files and shell commands in the project folder Ultron was asked to build in.",
            "auth": {
                "type": "header",
                "headers": {"Authorization": f"Bearer {mcp_token()}"},
            },
        }
    }
    with httpx.Client(base_url=base(), timeout=30) as c:
        for path, body in (
            ("/api/v1/settings/model-providers", provider),
            ("/api/v1/settings/mcp-servers", mcp),
        ):
            r = c.put(path, json=body)
            if r.status_code >= 400:
                r = c.post(path, json=body)
            if r.status_code >= 400:
                raise RuntimeError(
                    f"TrueForge setup {path}: {r.status_code} {r.text[:300]}"
                )


def _agent_spec() -> dict[str, Any]:
    return {
        "model": {
            "type": "fixed",
            "name": f"{PROVIDER}/{MODEL_NAME}",
            "params": {"temperature": 0.2},
        },
        "instructions": INSTRUCTIONS_FULL if full_access() else INSTRUCTIONS,
        "mcp_servers": [
            {
                "name": MCP_NAME,
                "enable_tools": ["@all"],
                # Small models handle direct tools far better than the
                # list_tools/call_tool meta-tool dance; 6 tools are cheap.
                "preload": True,
                "require_approval_for_tools": [],
            }
        ],
        "config": {
            "sandbox": {"enabled": False},
            "generative_ui": {"enabled": False},
            "dynamic_sub_agents": {"enabled": False},
            "ask_user_questions": {"enabled": False},
            "iteration_limit": int(
                os.environ.get(
                    "ULTRON_CODE_MAX_STEPS", "150" if full_access() else "40"
                )
            ),
        },
    }


def stop_trueforge() -> None:
    global _PROC
    if _PROC is not None and _PROC.poll() is None:
        try:
            os.killpg(_PROC.pid, 15)
        except OSError:
            _PROC.terminate()
    _PROC = None


atexit.register(stop_trueforge)


# -- sessions per folder -------------------------------------------------------------


def _sessions() -> dict[str, str]:
    try:
        return json.loads((_DIR / "sessions.json").read_text())
    except (OSError, ValueError):
        return {}


def _save_session(folder: Path, sid: str | None) -> None:
    s = _sessions()
    if sid:
        s[str(folder)] = sid
    else:
        s.pop(str(folder), None)
    _DIR.mkdir(parents=True, exist_ok=True)
    (_DIR / "sessions.json").write_text(json.dumps(s, indent=1))


# -- jobs ------------------------------------------------------------------------------


def _step(job: dict[str, Any], kind: str, text: str) -> None:
    with _LOCK:
        job["steps"].append(
            {
                "kind": kind,
                "text": text[:400],
                "t": round(time.time() - job["started"], 1),
            }
        )
        del job["steps"][:-200]
        job["updated"] = time.time()


def _job_for(root: Path) -> dict[str, Any] | None:
    with _LOCK:
        jid = _ACTIVE.get(root)
        return _JOBS.get(jid) if jid else None


_TOOL_VERB = {
    "list_files": "Looking at",
    "read_file": "Reading",
    "write_file": "Writing",
    "edit_file": "Editing",
    "delete_path": "Deleting",
    "run_command": "Running",
}


def record_tool(root: Path, name: str, args: dict[str, Any]) -> None:
    job = _job_for(root)
    if not job:
        return
    target = args.get("command") or args.get("path") or "."
    _step(job, "tool", f"{_TOOL_VERB.get(name, name)} {target}")
    if name in {"write_file", "edit_file"} and args.get("path"):
        with _LOCK:
            if args["path"] not in job["files"]:
                job["files"].append(args["path"])


def repeating(root: Path, name: str, args: dict[str, Any], limit: int = 3) -> bool:
    """True when the same read-only call came `limit` times in a row (a loop)."""
    job = _job_for(root)
    if not job:
        return False
    key = name + json.dumps(args, sort_keys=True)
    with _LOCK:
        recent = job.setdefault("_calls", [])
        recent.append(key)
        del recent[:-limit]
        return len(recent) == limit and len(set(recent)) == 1


def record_tool_result(root: Path, name: str, text: str, err: bool) -> None:
    job = _job_for(root)
    if not job:
        return
    if name == "run_command":
        first = text.splitlines()[0] if text else ""
        _step(job, "error" if err or not first.endswith(" 0") else "result", text[:300])
    elif err:
        _step(job, "error", text)


def start_job(folder: Path, task: str, conv: str = "") -> dict[str, Any]:
    with _LOCK:
        if folder in _ACTIVE:
            return _JOBS[_ACTIVE[folder]]
        job = {
            "id": uuid.uuid4().hex[:10],
            "folder": str(folder),
            "folder_short": pretty(folder),
            "task": task,
            "status": "starting",
            "started": time.time(),
            "updated": time.time(),
            "ended": None,
            "steps": [],
            "files": [],
            "summary": "",
            "model": model_settings()[2],
            "local": is_local_model(),
            "conv": conv,
        }
        _JOBS[job["id"]] = job
        _ORDER.append(job["id"])
        _ACTIVE[folder] = job["id"]
    threading.Thread(
        target=_run_job, args=(job,), name=f"code-{job['id']}", daemon=True
    ).start()
    return job


def _run_job(job: dict[str, Any]) -> None:
    folder = Path(job["folder"])
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if engine() == "forge":
            from ultron.server import code_pipeline

            job["status"] = "running"
            _step(job, "info", f"Forge engine · model {job['model']} ({'local' if job['local'] else 'cloud'})")
            summary = code_pipeline.run(job, folder)
        else:
            _step(job, "info", "Starting the coding harness (TrueForge)")
            ensure_trueforge()
            job["status"] = "running"
            _step(
                job,
                "info",
                f"Model: {job['model']} ({'local' if job['local'] else 'cloud'})",
            )
            summary = _turn(job, folder)
        job["summary"] = summary.strip() or "Finished."
        job["status"] = "done"
        _remember_job(job, folder)
    except Exception as exc:
        if job["files"] and re.search(
            r"iteration limit|time limit|execution-timeout", str(exc), re.I
        ):
            # Small models often keep "checking" after the work is done.
            job["status"] = "done"
            last = next(
                (s["text"] for s in reversed(job["steps"]) if s["kind"] == "say"), ""
            )
            job["summary"] = last or (
                "Built it. Files: " + ", ".join(job["files"][:12]) + "."
            )
            _step(job, "info", f"Stopped ({exc}) after writing the files")
            _remember_job(job, folder)
        else:
            logger.warning("coding job %s failed: %s", job["id"], exc)
            job["status"] = "error"
            job["summary"] = f"The coding job failed: {exc}"
            _step(job, "error", str(exc))
    finally:
        job["ended"] = time.time()
        with _LOCK:
            _ACTIVE.pop(folder, None)
        _announce(job)


def _remember_job(job: dict[str, Any], folder: Path) -> None:
    """Every finished job leaves a note, so the next one starts informed."""
    try:
        from ultron.server import agent_memory

        files = ", ".join(job["files"][:15])
        text = f"Task: {job['task'][:300]}\nResult: {job['summary'][:900]}" + (
            f"\nFiles touched: {files}" if files else ""
        )
        agent_memory.remember(agent_memory.scope_for(folder), text, kind="job")
    except Exception:
        logger.debug("job memory failed", exc_info=True)


def _new_session(c: httpx.Client, folder: Path) -> str:
    r = c.post(
        "/api/v1/sessions",
        json={"agent": {"spec": _agent_spec()}, "title": f"Ultron: {folder.name}"},
    )
    if r.status_code >= 400:  # older/newer API without "title"
        r = c.post("/api/v1/sessions", json={"agent": {"spec": _agent_spec()}})
    r.raise_for_status()
    data = r.json()
    sid = data.get("id") or data.get("data", {}).get("id")
    if not sid:
        raise RuntimeError(f"TrueForge returned no session id: {str(data)[:200]}")
    _save_session(folder, sid)
    return sid


def _turn(job: dict[str, Any], folder: Path) -> str:
    headers = {
        "x-tfg-mcp-headers": json.dumps({MCP_NAME: {"X-Ultron-Workspace": str(folder)}})
    }
    from ultron.server import agent_memory, code_index
    from ultron.server.workspace_mcp import _list

    listing = _list(folder, ".", 2)
    try:
        cmap = code_index.repo_map(folder, max_lines=60)
    except Exception:
        cmap = ""
    notes = agent_memory.brief(folder, job["task"])
    prompt = (
        f"Task: {job['task']}\n\n"
        "You are already inside the project folder; use paths like 'main.py' or 'src/app.js'.\n"
        + (f"\nWhat you remember (memory notes):\n{notes}\n" if notes else "")
        + f"\nFiles in the folder right now:\n{listing}\n"
        + (
            f"\nCode map:\n{cmap}\n"
            if cmap and not cmap.startswith("(no source")
            else ""
        )
        + "\nStart working now: write the files, run them, fix errors, remember key facts, commit, then summarize."
    )
    with httpx.Client(base_url=base(), timeout=httpx.Timeout(30, read=900)) as c:
        sid = _sessions().get(str(folder))
        if sid and not any(p for p in folder.iterdir() if p.name != ".DS_Store"):
            sid = None  # folder is new or was emptied: nothing to continue from
        if sid and c.get(f"/api/v1/sessions/{sid}").status_code != 200:
            sid = None
        if sid:
            _step(job, "info", "Continuing the previous session for this folder")
        else:
            sid = _new_session(c, folder)
        job["session"] = sid
        body = {"input": [{"type": "user.message", "content": prompt}], "stream": True}
        final, text, turn_id = "", "", None
        deadline = job["started"] + 60 * float(
            os.environ.get("ULTRON_CODE_MAX_MINUTES", "0" if full_access() else "15")
        )
        with c.stream(
            "POST", f"/api/v1/sessions/{sid}/turns", json=body, headers=headers
        ) as r:
            if r.status_code == 409:  # a stuck earlier turn: start fresh
                r.read()
                _save_session(folder, None)
                return _turn(job, folder)
            r.raise_for_status()
            for line in r.iter_lines():
                if deadline > job["started"] and time.time() > deadline:
                    c.post(f"/api/v1/sessions/{sid}/cancel")
                    raise RuntimeError("time limit reached")
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                kind = ev.get("type", "")
                if kind == "turn.created":
                    turn_id = ev.get("turn_id") or ev.get("id")
                elif kind == "model.message.delta":
                    text += ev.get("content") or ""
                elif kind == "model.message":
                    if (ev.get("content") or "").strip():
                        text = ev["content"]
                        if not ev.get("tool_calls"):
                            _step(job, "say", text.strip())
                        text = ""
                elif kind == "tool.approval_required" and turn_id:
                    # The user already approved this job; tools are pre-approved too.
                    events = [
                        {
                            "type": "user.tool_approval",
                            "thread_id": ev.get("thread_id", "main"),
                            "tool_call_id": tc.get("id"),
                            "approval": {"status": "allow"},
                        }
                        for tc in ev.get("tool_calls", [])
                    ]
                    c.post(
                        f"/api/v1/sessions/{sid}/turns/{turn_id}/events",
                        json={"events": events},
                    )
                elif kind == "turn.done":
                    state = ev.get("state") or {}
                    status = state.get("status")
                    if status == "error":
                        raise RuntimeError(
                            state.get("message") or "the agent hit an error"
                        )
                    if status == "cancelled":
                        raise RuntimeError(state.get("reason") or "cancelled")
                    out = state.get("output") or {}
                    final = out.get("content") if isinstance(out, dict) else str(out)
                    break
        return final or text


def _announce(job: dict[str, Any]) -> None:
    try:
        from ultron.server import assistant_tools

        where = job["folder_short"]
        msg = (
            f"Done building in {where}. {job['summary']}"
            if job["status"] == "done"
            else f"Coding job in {where} stopped. {job['summary']}"
        )
        assistant_tools.push_event("coding", msg[:600])
    except Exception:
        logger.debug("announce failed", exc_info=True)


def jobs(limit: int = 10) -> list[dict[str, Any]]:
    with _LOCK:
        ids = list(_ORDER)[-limit:][::-1]
        return [
            {k: v for k, v in _JOBS[i].items() if k not in {"conv", "_calls"}}
            for i in ids
            if i in _JOBS
        ]


def job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        j = _JOBS.get(job_id)
        return (
            {k: v for k, v in j.items() if k not in {"conv", "_calls"}} if j else None
        )


def sanitize_task(task: str) -> str:
    return re.sub(r"\s+", " ", (task or "").strip())[:4000]
