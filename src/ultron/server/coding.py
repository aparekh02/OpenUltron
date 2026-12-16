"""Ultron coding tools: "build me X in folder Y" -> a TrueForge coding job.

Same interface as pc_control: TOOLS, NAMES, run(name, args, said), execute().

Starting a job writes files and runs commands in the chosen folder, so it is
only *prepared* here ({"confirm": ...}); it starts after the user's yes.
Follow-ups in the same folder continue the same agent session.
"""

from __future__ import annotations

import re
import time
from typing import Any

from ultron.server import coding_harness as h

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "build_code",
            "description": (
                "Write or change software: hand a coding task to Ultron's coding agent, which creates/edits "
                "files and runs commands in ONE project folder (e.g. 'build a snake game in ~/projects/snake', "
                "'add tests to my todo app'). Use for any request to build, code, fix or extend a program. "
                "Follow-ups for the same folder continue the previous work."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {
                        "type": "string",
                        "description": "Project folder, e.g. '~/projects/snake' or just 'snake' (goes in ~/projects). Reuse the folder from earlier for follow-ups.",
                    },
                    "task": {
                        "type": "string",
                        "description": "What to build or change, in the user's words plus any details they gave.",
                    },
                },
                "required": ["folder", "task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "coding_status",
            "description": "Progress of Ultron's coding jobs (running or recently finished): what it's doing, files written, summary.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}


def _status() -> dict[str, Any]:
    out = []
    for j in h.jobs(5):
        last = next(
            (s["text"] for s in reversed(j["steps"]) if s["kind"] in {"tool", "say"}),
            "",
        )
        out.append(
            {
                "folder": j["folder_short"],
                "task": j["task"][:200],
                "status": j["status"],
                "minutes": round(((j["ended"] or time.time()) - j["started"]) / 60, 1),
                "files": j["files"][:20],
                "doing_now": last if j["status"] == "running" else "",
                "summary": j["summary"][:800],
            }
        )
    return {"jobs": out} if out else {"jobs": [], "note": "No coding jobs yet."}


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "coding_status":
        return _status()
    if name == "build_code":
        task = h.sanitize_task(args.get("task", ""))
        if not task:
            return "Ask the user what to build."
        try:
            folder = h.resolve_folder(args.get("folder", ""))
        except h.FolderError as exc:
            return str(exc)
        if h.full_access():  # the user granted full access: start right away
            return execute("build_code", {"folder": str(folder), "task": task})
        where = h.pretty(folder)
        exists = folder.exists() and any(folder.iterdir())
        model = h.model_settings()[2]
        return {
            "confirm": (
                f"I'll have my coding agent {'work on the existing project in' if exists else 'build this in'} "
                f"{where}, using {model}{' on your own hardware' if h.is_local_model() else ''}. "
                "It can create and change files and run commands in that folder. Go ahead?"
            ),
            "action": "build_code",
            "args": {"folder": str(folder), "task": task},
        }
    raise ValueError(f"unknown tool {name}")


def execute(action: str, args: dict[str, Any]) -> str:
    if action != "build_code":
        raise ValueError(f"unknown action {action}")
    from pathlib import Path

    folder = h.resolve_folder(
        args["folder"]
    )  # re-check: never trust the stored draft blindly
    if folder != Path(args["folder"]):
        raise ValueError("folder changed")
    job = h.start_job(folder, args["task"])
    return (
        f"On it. My coding agent is building in {job['folder_short']}. "
        "I'll tell you when it's done; ask me for coding status any time."
    )


_INTENT = re.compile(
    r"(?:(?:hey )?ultron,?\s+)?(?:can you |could you |please |go |now )*"
    r"(?P<verb>build|make|create|code|write|program|develop|scaffold|add|fix|implement|extend|"
    r"update|change|refactor|improve|finish|continue)\b(?P<what>.*?)\s+"
    r"(?:in|into|inside|under|at|to)\s+(?:the |my |a )?(?:new )?"
    r"(?:folder|directory|dir|project|repo)?\s*(?:called |named )?"
    r"(?P<folder>~/[\w./-]+|/[\w./-]+|[\w][\w.-]*(?:/[\w.-]+)*)"
    r"(?:\s+(?:folder|directory|project|repo))?\s*[.!?]*",
    re.I,
)


_VERB = re.compile(_INTENT.pattern.split(r"\b(?P<what>")[0] + r"\b", re.I)


def _follow_up(said: str) -> dict[str, str] | None:
    """'fix the timer in neon-timer: one row please' -> an existing project folder."""
    if not _VERB.match(said):
        return None
    root = h.code_root()
    try:
        names = {p.name.lower(): p.name for p in root.iterdir() if p.is_dir()}
    except OSError:
        return None
    for tok in re.findall(r"[\w][\w.-]*", said):
        name = names.get(tok.lower().rstrip("."))
        if name and ("-" in name or "_" in name or len(name) >= 5):
            return {"folder": name, "task": said.strip()}
    return None


def intent(said: str) -> dict[str, str] | None:
    """'build a snake game in ~/projects/snake' -> {folder, task}; None if not a coding ask."""
    said = (said or "").strip()
    m = _INTENT.fullmatch(said)
    if not m or len(m.group("what").split()) < 1:
        return _follow_up(said)
    folder = m.group("folder").rstrip(".")
    if folder.lower() in {
        "python",
        "javascript",
        "typescript",
        "rust",
        "go",
        "swift",
        "java",
        "react",
        "html",
        "it",
        "there",
        "here",
        "the",
    }:
        return None  # "write it in python" names a language, not a folder
    # The agent already works inside the folder; "in the folder X" only confuses it.
    task = (m.group("verb") + m.group("what")).strip(" ,.")
    return {"folder": folder, "task": task[:1].upper() + task[1:]}
