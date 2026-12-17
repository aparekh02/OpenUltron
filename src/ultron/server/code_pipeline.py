"""Forge: Ultron's own coding engine, built so small local models produce working projects.

An open-ended agent loop ("here are tools, go") falls apart with a 2-8B model:
it loses track, loops, writes half files, and forgets the project. Forge keeps
the model on rails and lets code do everything code can do:

  1. PLAN   the model fills a JSON form (enforced by Ollama's structured output):
            stack, files with purposes, run command. Code fixes up the plan
            (stack presets, safe paths, write order).
  2. WRITE  one whole file per call, with exactly the context that file needs
            (the page's HTML when writing its JS, sibling modules when writing
            Python), sized to the model's context window.
  3. CHECK  deterministic: compile every file, run the program, load web pages in
            headless Chrome (JS errors, missing files), make sure the JS only uses
            element ids that exist in the HTML, run tests.
  4. FIX    each problem goes back to the model with the exact error, the line,
            and the file; repeat until clean or out of rounds.
  5. SAVE   git commit, and project state in .ultron/state.json: what the project
            is, every request so far and its result, what each file is for. The
            next request in that folder starts from it (plus Ultron's memory and
            the code map), so follow-ups keep context.

Bigger models get the same pipeline with larger budgets (ULTRON_CODE_NUM_CTX,
ULTRON_CODE_MAX_FILES, ULTRON_CODE_FIX_ROUNDS).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from ultron.server import coding_harness as h

logger = logging.getLogger(__name__)

STATE_DIR = ".ultron"
_SKIP = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    STATE_DIR,
    ".DS_Store",
    "dist",
    "build",
}
_TEXT_EXT = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".htm",
    ".css",
    ".json",
    ".md",
    ".txt",
    ".toml",
    ".yaml",
    ".yml",
    ".sh",
    ".svg",
    ".csv",
    ".ini",
    ".cfg",
    ".sql",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".h",
    ".cpp",
    ".rb",
    ".php",
    ".swift",
    ".kt",
    ".lua",
    ".gitignore",
    ".env.example",
}
_LANG = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".json": "json",
    ".md": "markdown",
    ".ts": "typescript",
    ".sh": "bash",
}

STACKS: dict[str, dict[str, Any]] = {
    "web": {
        "desc": "runs in the browser: games, pages, visual apps, dashboards, anything with a UI. Plain HTML + CSS + JS, no build step, no frameworks, no CDN",
        "files": [
            (
                "index.html",
                "page structure; links style.css and script.js; every element the JS uses has an id",
            ),
            ("style.css", "all styling"),
            ("script.js", "all behaviour and game/app logic"),
        ],
        "run": "open index.html",
    },
    "python": {
        "desc": "command-line programs, scripts, automation, data processing (Python 3, standard library)",
        "files": [("main.py", "entry point")],
        "run": "python3 main.py",
    },
    "node": {
        "desc": "command-line program or small server in JavaScript (Node 22, no npm packages unless essential)",
        "files": [("main.js", "entry point")],
        "run": "node main.js",
    },
    "other": {"desc": "anything else (you choose the files)", "files": [], "run": ""},
}


# -- settings ---------------------------------------------------------------------


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def num_ctx() -> int:
    return _int("ULTRON_CODE_NUM_CTX", _int("ULTRON_NUM_CTX", 16384))


def max_files() -> int:
    return _int("ULTRON_CODE_MAX_FILES", 8)


def fix_rounds() -> int:
    return _int("ULTRON_CODE_FIX_ROUNDS", 4)


def prompt_budget(reserve_tokens: int) -> int:
    """Characters of prompt that fit next to `reserve_tokens` of output (~3.2 chars/token for code)."""
    return max(4000, int((num_ctx() - reserve_tokens - 300) * 3.2))


# -- model ------------------------------------------------------------------------


class LLM:
    """Ollama's native /api/chat (structured output, thinking off) or any OpenAI-compatible endpoint."""

    def __init__(self) -> None:
        self.url, self.key, self.model = h.model_settings()
        self.native = not os.environ.get("ULTRON_CODE_BASE_URL", "").strip()
        self.host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        self.calls = 0
        self.tokens = 0

    def chat(
        self,
        system: str,
        user: str,
        *,
        schema: dict | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.2,
        on_text: Callable[[str], None] | None = None,
    ) -> tuple[str, bool]:
        """Returns (text, cut_off). Retries dropped connections (the model may be on another machine)."""
        for attempt in range(3):
            try:
                return self._chat(
                    system, user, schema, max_tokens, temperature, on_text
                )
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", 0)
                if attempt == 2 or (status and status < 500 and status != 429):
                    raise RuntimeError(f"model connection failed: {exc}") from exc
                logger.warning("model call failed (%s); retrying", exc)
                time.sleep(3 * (attempt + 1))
        raise AssertionError("unreachable")

    def _chat(
        self, system, user, schema, max_tokens, temperature, on_text
    ) -> tuple[str, bool]:
        self.calls += 1
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        timeout = httpx.Timeout(connect=20, read=600, write=60, pool=30)
        out: list[str] = []
        cut = False
        if self.native:
            body: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "think": False,
                "keep_alive": "30m",
                "options": {
                    "temperature": temperature,
                    "num_predict": max_tokens,
                    "num_ctx": num_ctx(),
                    "top_p": 0.9,
                    "repeat_penalty": 1.05,
                    "repeat_last_n": 256,
                },
            }
            if schema:
                body["format"] = schema
            with httpx.stream(
                "POST", f"{self.host}/api/chat", json=body, timeout=timeout
            ) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if d.get("error"):
                        raise RuntimeError(d["error"])
                    piece = (d.get("message") or {}).get("content") or ""
                    if piece:
                        out.append(piece)
                        if on_text:
                            on_text(piece)
                    if d.get("done"):
                        cut = d.get("done_reason") == "length"
                        self.tokens += int(d.get("eval_count") or 0)
        else:
            if schema:
                messages[-1]["content"] += (
                    "\n\nReply with ONLY a JSON object matching this schema:\n"
                    + json.dumps(schema)
                )
            body = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            headers = {"authorization": f"Bearer {self.key}"}
            with httpx.stream(
                "POST",
                f"{self.url}/chat/completions",
                json=body,
                headers=headers,
                timeout=timeout,
            ) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if not line.startswith("data:") or line.strip() == "data: [DONE]":
                        continue
                    d = json.loads(line[5:])
                    ch = (d.get("choices") or [{}])[0]
                    piece = (ch.get("delta") or {}).get("content") or ""
                    if piece:
                        out.append(piece)
                        if on_text:
                            on_text(piece)
                    if ch.get("finish_reason") == "length":
                        cut = True
        return "".join(out), cut

    def json(
        self, system: str, user: str, schema: dict, max_tokens: int = 1500
    ) -> dict:
        text, _ = self.chat(
            system, user, schema=schema, max_tokens=max_tokens, temperature=0.1
        )
        return parse_json(text)


def parse_json(text: str) -> dict:
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                pass
    return {}


def extract_code(text: str, path: str) -> str:
    """The file body from a model reply: the largest fenced block, else the whole reply."""
    blocks = re.findall(r"```[\w.+-]*[ \t]*\n(.*?)```", text, re.S)
    if blocks:
        body = max(blocks, key=len)
    elif "```" in text:  # cut off before the closing fence
        body = re.split(r"```[\w.+-]*[ \t]*\n", text, maxsplit=1)[-1]
    else:
        body = text
    body = body.strip("\n")
    # Some models repeat the file name as a first line: "index.html" or "// script.js".
    first = body.split("\n", 1)[0].strip()
    if first.strip("/#<!-> ").lower() in {path.lower(), Path(path).name.lower()}:
        body = body.split("\n", 1)[1] if "\n" in body else ""
    return salvage(path, body).rstrip() + "\n"


def salvage(path: str, body: str) -> str:
    """Small models wrap JS in <script> or write a whole page into script.js: keep the code."""
    ext = Path(path).suffix.lower()
    tag = {".js": "script", ".mjs": "script", ".cjs": "script", ".css": "style"}.get(
        ext
    )
    if not tag or "<" + tag not in body.lower():
        return body
    blocks = re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", body, re.S | re.I)
    blocks = [b for b in blocks if b.strip()]
    if blocks:
        return max(blocks, key=len).strip("\n")
    return re.sub(rf"</?{tag}\b[^>]*>", "", body, flags=re.I)


# -- project state -------------------------------------------------------------------


def _files(folder: Path) -> list[str]:
    out = []
    for dp, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP and not d.startswith("."))
        for n in sorted(names):
            if n in _SKIP or (n.startswith(".") and n != ".gitignore"):
                continue
            out.append(str((Path(dp) / n).relative_to(folder)))
        if len(out) > 400:
            break
    return out


def _is_text(path: str) -> bool:
    p = Path(path)
    return p.suffix.lower() in _TEXT_EXT or p.name in {
        "Makefile",
        "Dockerfile",
        ".gitignore",
    }


def _read(folder: Path, rel: str, limit: int = 200_000) -> str:
    try:
        return (folder / rel).read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def load_state(folder: Path) -> dict[str, Any]:
    try:
        return json.loads((folder / STATE_DIR / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(folder: Path, state: dict[str, Any]) -> None:
    d = folder / STATE_DIR
    d.mkdir(exist_ok=True)
    state["history"] = state.get("history", [])[-30:]
    (d / "state.json").write_text(json.dumps(state, indent=2))


def infer_stack(paths: list[str]) -> str:
    ext = {Path(p).suffix.lower() for p in paths}
    if ext & {".html", ".htm"}:
        return "web"
    if ".py" in ext:
        return "python"
    if ext & {".js", ".mjs"}:
        return "node"
    return "other"


def project_context(folder: Path, state: dict[str, Any], task: str, budget: int) -> str:
    """What the planner knows about an existing project: state, history, files, outline, contents."""
    files = _files(folder)
    if not files:
        return ""
    parts = []
    stack = state.get("stack") or infer_stack(files)
    parts.append(
        f"EXISTING PROJECT (stack: {stack}). {state.get('summary', '')}".strip()
    )
    if state.get("run"):
        parts.append(f"Run with: {state['run']}")
    hist = state.get("history", [])[-6:]
    if hist:
        parts.append(
            "EARLIER REQUESTS (oldest first):\n"
            + "\n".join(
                f"- {x['task'][:200]} -> {x.get('result', '')[:200]}" for x in hist
            )
        )
    purposes = state.get("files", {})
    lines = []
    for f in files[:80]:
        try:
            size = (folder / f).stat().st_size
        except OSError:
            size = 0
        lines.append(
            f"- {f} ({size} bytes){': ' + purposes[f] if f in purposes else ''}"
        )
    parts.append("FILES:\n" + "\n".join(lines))
    try:
        from ultron.server import agent_memory

        mem = agent_memory.brief(folder, task, limit=6)
        if mem.strip():
            parts.append("NOTES FROM MEMORY:\n" + mem[:1500])
    except Exception:
        logger.debug("memory brief failed", exc_info=True)
    used = sum(len(p) for p in parts)
    texts = [f for f in files if _is_text(f)]
    total = sum(len(_read(folder, f)) for f in texts)
    if used + total + 200 < budget:  # small project: show everything
        for f in texts:
            parts.append(f"--- {f} ---\n{_read(folder, f)}")
    else:
        try:
            from ultron.server import code_index

            code_index.refresh(folder)
            parts.append(
                "CODE OUTLINE:\n"
                + code_index.repo_map(folder, max_lines=120)[
                    : max(0, budget - used - 200)
                ]
            )
        except Exception:
            logger.debug("repo map failed", exc_info=True)
    return "\n\n".join(parts)[:budget]


# -- plan -------------------------------------------------------------------------------

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "stack": {"type": "string", "enum": list(STACKS)},
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": ["create", "modify", "delete"],
                    },
                    "purpose": {"type": "string"},
                },
                "required": ["path", "action", "purpose"],
            },
        },
        "run": {"type": "string"},
        "examples": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "stack", "files", "run", "examples"],
}

PLAN_SYSTEM = (
    "You are the lead engineer planning a small software project. Decide the files to create or change. "
    "Prefer FEW files. Keep it simple and dependency-free. Reply with JSON only."
)


def safe_rel(path: str, folder: Path) -> str | None:
    p = str(path or "").strip().strip("`'\" ").replace("\\", "/")
    p = re.sub(r"^\./", "", p)
    if p.startswith(("/", "~")):
        try:
            p = str(Path(os.path.expanduser(p)).resolve().relative_to(folder.resolve()))
        except ValueError:
            p = Path(p).name
    parts = [x for x in p.split("/") if x and x != "."]
    if (
        parts and parts[0] == folder.name and len(parts) > 1
    ):  # "snake/index.html" inside snake/
        parts = parts[1:]
    if not parts or ".." in parts or any(x in _SKIP for x in parts):
        return None
    return "/".join(parts)


def plan(llm: LLM, folder: Path, task: str, state: dict[str, Any]) -> dict[str, Any]:
    existing = _files(folder)
    ctx = project_context(folder, state, task, prompt_budget(1500) - 3000)
    stacks = "\n".join(f"- {k}: {v['desc']}" for k, v in STACKS.items())
    if existing:
        ask = (
            f"{ctx}\n\nREQUEST: {task}\n\n"
            "Plan the change. List ONLY the files that must be created, modified or deleted to do the request "
            "(use action 'modify' for existing files). Keep the existing stack. 'summary' = one sentence on what you'll change. "
            "'examples' = for command-line programs, 1-4 shell commands that use the NEW feature (exact arguments); [] for web pages."
        )
    else:
        ask = (
            f"REQUEST: {task}\n\nStacks:\n{stacks}\n\n"
            "Games, visual apps and anything with a UI use 'web' unless the user asked for something else. "
            f"List the files to create (at most {max_files()}). 'summary' = one sentence describing the project. "
            "'run' = the command to run it. 'examples' = for command-line programs, 2-5 shell commands that exercise every "
            'feature with concrete arguments, in order (e.g. add something, then list it); use one-word values or put "double quotes" around values with spaces; [] for web pages.'
        )
    raw = llm.json(PLAN_SYSTEM, ask, PLAN_SCHEMA)
    return fix_plan(raw, folder, task, existing, state)


def fix_plan(
    raw: dict, folder: Path, task: str, existing: list[str], state: dict[str, Any]
) -> dict[str, Any]:
    """Make the model's plan safe and complete."""
    files: list[dict[str, str]] = []
    seen = set()
    for f in raw.get("files") or []:
        if not isinstance(f, dict):
            continue
        rel = safe_rel(f.get("path", ""), folder)
        if not rel or rel in seen:
            continue
        seen.add(rel)
        action = (
            f.get("action")
            if f.get("action") in {"create", "modify", "delete"}
            else "create"
        )
        if action == "create" and rel in existing:
            action = "modify"
        if action in {"modify", "delete"} and rel not in existing:
            action = "create" if action == "modify" else None
        if action:
            files.append(
                {
                    "path": rel,
                    "action": action,
                    "purpose": str(f.get("purpose") or "")[:300],
                }
            )
    stack = state.get("stack") or (infer_stack(existing) if existing else None)
    if not stack:
        stack = raw.get("stack") if raw.get("stack") in STACKS else "other"
        named = infer_stack([f["path"] for f in files]) if files else "other"
        if named != "other":
            stack = named  # trust the file names over the label
        if stack == "other" and not files:
            stack = (
                "web"
                if re.search(
                    r"\b(game|page|site|website|app|ui|dashboard|visual|animation)\b",
                    task,
                    re.I,
                )
                else "python"
            )
    if not existing:
        # New project: start from the stack's preset files so the basics always exist.
        preset = STACKS[stack]["files"]
        names = {f["path"] for f in files}
        if stack == "web":
            files = [
                f
                for f in files
                if Path(f["path"]).suffix.lower() not in {".html", ".css", ".js"}
                or f["path"] in {p for p, _ in preset}
            ]
            names = {f["path"] for f in files}
        for p, purpose in reversed(preset):
            if p not in names and not (
                stack != "web" and any(Path(n).suffix == Path(p).suffix for n in names)
            ):
                files.insert(0, {"path": p, "action": "create", "purpose": purpose})
        files = files[: max_files()]
    if existing and not files:
        # The model didn't name files: change the main ones.
        main = [
            p
            for p in existing
            if _is_text(p) and not p.endswith((".md", ".json", ".gitignore"))
        ][:3]
        files = [{"path": p, "action": "modify", "purpose": ""} for p in main]
    run = str(raw.get("run") or state.get("run") or STACKS[stack]["run"]).strip()
    if stack == "web":
        run = (
            "open index.html"
            if (folder / "index.html").exists()
            or any(f["path"] == "index.html" for f in files)
            else run
        )
    entry = (
        run.split()[1]
        if len(run.split()) > 1 and run.split()[0] in {"python", "python3", "node"}
        else ""
    )
    examples = []
    for ex in raw.get("examples") or []:
        ex = (
            str(ex).strip().strip("`$ ").replace("python ", "python3 ", 1)
            if isinstance(ex, str)
            else ""
        )
        if not ex or len(ex) > 300 or not re.match(r"^(python3?|node)\s+[\w./-]+", ex):
            continue
        if re.search(r"[;&|`]|\$\(|\brm\b|\bsudo\b|>\s*/", ex):
            continue
        examples.append(ex)
    if run.startswith("python "):
        run = "python3 " + run[7:]
    return {
        "summary": str(raw.get("summary") or task)[:400],
        "examples": examples[:5] if stack in {"python", "node", "other"} else [],
        "entry": entry,
        "stack": stack,
        "files": order_files(files, stack),
        "run": run[:200],
    }


def order_files(files: list[dict[str, str]], stack: str) -> list[dict[str, str]]:
    """Write what others depend on first: HTML before CSS/JS; Python helpers before main; tests last."""

    def key(f: dict[str, str]) -> tuple:
        p = f["path"].lower()
        name = Path(p).name
        test = name.startswith("test") or "/tests/" in f"/{p}"
        ext = Path(p).suffix
        if stack == "web":
            rank = {".html": 0, ".css": 1, ".js": 2}.get(ext, 3)
        else:
            rank = (
                2
                if name
                in {"main.py", "app.py", "main.js", "index.js", "cli.py", "__main__.py"}
                else 1
            )
            if name in {"package.json", "requirements.txt", "pyproject.toml"}:
                rank = 0
        return (f["action"] == "delete", test, rank, p)

    return sorted(files, key=key)


# -- write ---------------------------------------------------------------------------------

WRITE_SYSTEM = (
    "You are an expert programmer. You write ONE complete file of a project. "
    "Reply with ONLY the full file content inside a single code block. No explanations before or after. "
    "The code must be complete and working: no placeholders, no TODO, no '...', no omitted parts."
)


def _rules(path: str, stack: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in {".html", ".htm"}:
        return (
            'Rules: a full HTML5 document. Link the stylesheet with <link rel="stylesheet" href="style.css"> and the script '
            'with <script src="script.js" defer></script> (if the project has them). Give every element the script needs a '
            "clear id. No inline <script> logic, no CDN or external files."
        )
    if ext == ".css":
        return "Rules: ONLY CSS code (no HTML, no JavaScript). Style the ids (#id) and classes (.class) listed above. Modern, clean, responsive."
    if ext in {".js", ".mjs"} and stack == "web":
        return (
            "Rules: ONLY JavaScript code (no HTML tags). Plain browser JS, no import/export, no libraries. Use ONLY the "
            "element ids listed above, exactly as spelled (document.getElementById). The script is loaded with defer, so the "
            "page is ready. All logic must actually work."
        )
    if ext in {".js", ".mjs"}:
        return "Rules: Node.js 22, CommonJS require, built-in modules only unless package.json lists more."
    if ext == ".py":
        return (
            "Rules: Python 3.11+, standard library only unless the plan says otherwise. Put the entry point under "
            'if __name__ == "__main__":. Command-line arguments with argparse (positional arguments for the main values). '
            "Store data files next to the script: Path(__file__).with_name('data.json'). Don't wrap everything in a "
            "catch-all try/except that hides errors; show clear messages for bad input."
        )
    if ext == ".json":
        return "Rules: valid JSON only."
    return ""


def html_outline(html: str) -> str:
    """Compact element list of a page: what JS/CSS need, without a full copy to parrot back."""
    out = []
    for m in re.finditer(r"<(\w+)([^>]*)>([^<]{0,40})", html):
        tag, attrs, text = m.group(1).lower(), m.group(2), m.group(3).strip()
        if tag in {"html", "head", "meta", "title", "link", "script", "br", "body"}:
            continue
        idm = re.search(r"\bid\s*=\s*[\"']([\w-]+)", attrs)
        cls = re.search(r"\bclass\s*=\s*[\"']([^\"']+)", attrs)
        extra = re.findall(
            r"\b(type|width|height|placeholder|value)\s*=\s*[\"']([^\"']*)", attrs
        )
        if (
            not idm
            and not cls
            and tag
            not in {
                "canvas",
                "button",
                "input",
                "select",
                "textarea",
                "form",
                "svg",
                "table",
            }
        ):
            continue
        sel = (
            tag
            + (f"#{idm.group(1)}" if idm else "")
            + "".join(f".{c}" for c in (cls.group(1).split() if cls else []))
        )
        bits = " ".join(f'{k}="{v}"' for k, v in extra)
        out.append(
            f"{sel}{' ' + bits if bits else ''}{' (text: ' + text + ')' if text else ''}"
        )
    ids = re.findall(r"\bid\s*=\s*[\"']([\w-]+)", html)
    return "\n".join(out[:120]) + f"\nALL IDS: {', '.join(ids) or '(none)'}"


def _related(
    folder: Path,
    path: str,
    plan_files: list[dict[str, str]],
    written: dict[str, str],
    budget: int,
) -> str:
    """Contents of the files this one has to agree with, within budget."""
    ext = Path(path).suffix.lower()
    all_paths = [f["path"] for f in plan_files] + [
        p for p in _files(folder) if p not in {f["path"] for f in plan_files}
    ]

    def content(p: str) -> str:
        return written.get(p) if p in written else _read(folder, p)

    want: list[str] = []
    if ext in {".js", ".css"}:
        want = [p for p in all_paths if p.endswith((".html", ".htm"))]
        if ext == ".js":
            want += [p for p in all_paths if p.endswith(".js") and p != path]
    elif ext in {".html", ".htm"}:
        want = [
            p
            for p in all_paths
            if p.endswith((".js", ".css")) and (folder / p).exists()
        ]
    elif ext == ".py":
        want = [p for p in all_paths if p.endswith(".py") and p != path]
    else:
        want = [p for p in all_paths if p != path and _is_text(p)]
    out, used = [], 0
    for p in dict.fromkeys(want):
        c = content(p)
        if not c:
            continue
        if ext in {".js", ".css"} and p.endswith((".html", ".htm")):
            block = f"--- elements in {p} (selector, attributes) ---\n{html_outline(c)}"
        else:
            block = f"--- {p} ---\n{c}"
        if used + len(block) > budget:
            # Too big to include: the outline still tells the model what's there.
            names = re.findall(r"(?:def|class|function)\s+(\w+)|id=\"([\w-]+)\"", c)
            outline = ", ".join(a or b for a, b in names[:60])
            block = f"--- {p} (outline) ---\n{outline}"
            if used + len(block) > budget:
                continue
        out.append(block)
        used += len(block)
    return "\n\n".join(out)


def write_file(
    llm: LLM,
    job: dict,
    folder: Path,
    task: str,
    the_plan: dict,
    f: dict[str, str],
    written: dict[str, str],
    note: str = "",
) -> str:
    path = f["path"]
    current = _read(folder, path) if f["action"] == "modify" else ""
    cap = {".html": 2500, ".htm": 2500, ".css": 2500, ".json": 1200, ".md": 1500}.get(
        Path(path).suffix.lower(), 6000
    )
    if num_ctx() >= 32768:
        cap *= 2
    out_tokens = min(cap + int(len(current) / 3), max(1200, num_ctx() // 2))
    budget = prompt_budget(out_tokens) - len(current) - 2500
    listing = "\n".join(
        f"- {x['path']}: {x['purpose']}{'  <- THIS FILE' if x['path'] == path else ''}"
        for x in the_plan["files"]
    )
    parts = [
        f"REQUEST: {task}",
        f"PROJECT: {the_plan['summary']}",
        f"FILES:\n{listing}",
    ]
    rel = _related(folder, path, the_plan["files"], written, max(1500, budget))
    if rel:
        parts.append(f"OTHER FILES (your file must match them):\n{rel}")
    if current:
        parts.append(
            f"CURRENT CONTENT OF {path} (change it to do the request; keep everything else working):\n{current}"
        )
    parts.append(_rules(path, the_plan["stack"]))
    examples = the_plan.get("examples") or []
    if examples and (
        path == the_plan.get("entry")
        or path.endswith((".py", ".js"))
        and len(the_plan["files"]) == 1
    ):
        parts.append(
            "THESE EXACT COMMANDS MUST WORK (they are run as tests, in order, in the project folder):\n"
            + "\n".join(examples)
        )
    if note:
        parts.append(note)
    parts.append(f"Write the complete `{path}` now ({f['purpose'] or 'as planned'}).")
    lang = _LANG.get(Path(path).suffix.lower(), "")
    chars = [0]
    last = [0.0]

    def progress(piece: str) -> None:
        chars[0] += len(piece)
        if time.time() - last[0] > 1.5:
            last[0] = time.time()
            job["live"] = (
                f"{'Editing' if current else 'Writing'} {path} · {chars[0] // 1024 + 1} KB"
            )

    text, cut = llm.chat(
        WRITE_SYSTEM,
        "\n\n".join(p for p in parts if p) + f"\n\n```{lang}",
        max_tokens=out_tokens,
        on_text=progress,
    )
    if "```" not in text[:20]:
        text = f"```{lang}\n" + text  # we opened the fence in the prompt
    body = extract_code(text, path)
    if cut:
        raise _CutOff(path, body)
    return body


class _CutOff(Exception):
    def __init__(self, path: str, body: str) -> None:
        super().__init__(f"{path} was cut off")
        self.path, self.body = path, body


def syntax_error(path: str, body: str) -> str | None:
    """Compile a candidate file without writing it into the project. The error text, or None."""
    import tempfile

    ext = Path(path).suffix.lower()
    if ext == ".py":
        try:
            compile(body, path, "exec")
            return None
        except SyntaxError as exc:
            line = (exc.text or "").strip()
            return f"SyntaxError: {exc.msg} (line {exc.lineno}: {line[:160]})"
    if ext in {".js", ".mjs", ".cjs"}:
        node = shutil.which("node", path=_env()["PATH"])
        if not node:
            return None
        with tempfile.NamedTemporaryFile("w", suffix=ext, delete=False) as t:
            t.write(body)
        try:
            code, out = run_cmd(
                [node, "--check", t.name], Path(tempfile.gettempdir()), 30
            )
        finally:
            os.unlink(t.name)
        if code:
            m = re.search(r":(\d+)\n(.*)\n", out)
            return f"{headline(out)}" + (
                f" (line {m.group(1)}: {m.group(2).strip()[:160]})" if m else ""
            )
    return None


def looks_valid(path: str, body: str, old: str = "") -> str | None:
    """A reason the written file is obviously wrong, or None."""
    s = body.strip()
    ext = Path(path).suffix.lower()
    if len(s) < 10:
        return "the file came back empty"
    if re.search(
        r"^\s*(//|#|<!--)?\s*\.\.\.\s*(rest|existing|remaining|same)", s, re.I | re.M
    ) or re.search(
        r"(rest of (the )?(code|file)|existing code) (stays|remains|unchanged|here)",
        s,
        re.I,
    ):
        return "it left out parts of the file ('rest of code' placeholders); write the whole file"
    if ext in {".html", ".htm"} and "<" not in s:
        return "that isn't HTML"
    head = s[:400].lower()
    if ext in {".js", ".mjs", ".cjs", ".css", ".py", ".json"} and re.search(
        r"<!doctype|<html|<head>|<body", head
    ):
        return (
            f"you wrote HTML, but {path} must contain only {_LANG.get(ext, ext)} code"
        )
    if (
        ext == ".css"
        and re.search(r"\b(function|const|let|document\.)\b", s)
        and "{" in s
        and ";" in s
        and "=>" in s
    ):
        return f"you wrote JavaScript, but {path} must contain only CSS"
    if ext == ".json":
        try:
            json.loads(s)
        except ValueError as exc:
            return f"invalid JSON: {exc}"
    if old and len(s) < 0.35 * len(old.strip()) and len(old) > 600:
        return f"the new version is much shorter than the old one ({len(s)} vs {len(old)} chars); keep the parts you didn't need to change"
    err = syntax_error(path, body)
    if err:
        return f"it doesn't compile: {err}"
    return None


# -- check -------------------------------------------------------------------------------


def run_cmd(
    cmd: list[str] | str, cwd: Path, timeout: float, env: dict | None = None
) -> tuple[int | None, str]:
    """(exit code or None on timeout, combined output). Kills the whole process group."""
    import tempfile

    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            shell=isinstance(cmd, str),
            start_new_session=True,
            env=env or _env(),
        )
        try:
            code: int | None = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = None
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
        out.seek(0)
        return code, out.read().decode("utf-8", "replace")[-6000:]


def run_project(
    cmd: list[str] | str, cwd: Path, timeout: float
) -> tuple[int | None, str]:
    """Run generated code. Without full access it gets the same kernel sandbox and scrubbed
    environment as the agent's own commands: writes only in the project/tmp, no secret reads,
    no connections to Ultron's services."""
    if h.full_access():
        return run_cmd(cmd, cwd, timeout)
    from ultron.server import workspace_mcp as wm

    command = cmd if isinstance(cmd, str) else " ".join(_shq(c) for c in cmd)
    return run_cmd(wm._argv(cwd, command), cwd, timeout, env=wm._clean_env(cwd))


def _shq(s: str) -> str:
    import shlex

    return shlex.quote(s)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    extra = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")]
    env["PATH"] = ":".join(extra + [env.get("PATH", "/usr/bin:/bin")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("VIRTUAL_ENV", None)
    return env


def _py() -> str:
    for c in (
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/usr/bin/python3",
    ):
        if Path(c).exists():
            return c
    return shutil.which("python3") or sys.executable


def _problem(file: str | None, message: str, line: int | None = None) -> dict[str, Any]:
    return {"file": file, "message": message.strip()[:1800], "line": line}


def headline(message: str) -> str:
    """The most telling line of an error: 'SyntaxError: ...' rather than a path."""
    lines = [x.strip() for x in message.splitlines() if x.strip()]
    for x in reversed(lines):
        if re.search(
            r"(Error|Exception|error:|failed|doesn't exist|never loads|uses element|shows nothing|cut off|Unexpected)",
            x,
        ) and not x.startswith("at "):
            return x[:220]
    return (lines[0] if lines else message)[:220]


def _attribute(
    text: str, folder: Path, files: list[str]
) -> tuple[str | None, int | None]:
    """The project file (and line) an error message points at: the deepest frame inside the project."""
    root = str(folder.resolve())
    hits: list[tuple[str, int]] = []
    for m in re.finditer(r"File \"([^\"]+)\", line (\d+)", text):
        hits.append((m.group(1), int(m.group(2))))
    for m in re.finditer(
        r"((?:file://)?/[^\s:()'\"]+\.(?:js|mjs|cjs|html|py)):(\d+)", text
    ):
        hits.append((m.group(1).removeprefix("file://"), int(m.group(2))))
    for path, line in reversed(hits):
        try:
            rel = str(Path(path).resolve().relative_to(root))
        except (ValueError, OSError):
            continue
        if rel in files:
            return rel, line
    for f in files:  # a bare file name mentioned
        if re.search(rf"\b{re.escape(Path(f).name)}\b", text):
            return f, None
    return None, None


_JS_GLOBALS = set(
    "if for while switch catch function return typeof new await yield super import require setTimeout setInterval "
    "clearTimeout clearInterval requestAnimationFrame cancelAnimationFrame alert confirm prompt parseInt parseFloat "
    "isNaN isFinite Number String Boolean Array Object Symbol BigInt Math Date JSON Promise Map Set WeakMap WeakSet "
    "Error TypeError RangeError RegExp Intl fetch console encodeURIComponent decodeURIComponent encodeURI decodeURI "
    "structuredClone queueMicrotask Image Audio Option getComputedStyle btoa atob URL URLSearchParams FormData Blob "
    "File FileReader Event CustomEvent KeyboardEvent MouseEvent AbortController TextEncoder TextDecoder Worker "
    "Notification WebSocket XMLHttpRequest Proxy Reflect DOMParser ResizeObserver IntersectionObserver MutationObserver "
    "performance matchMedia scrollTo open close print postMessage Uint8Array Float32Array Int32Array ArrayBuffer "
    "DataView eval Function constructor catch".split()
)
_ID_USE = re.compile(
    r"getElementById\(\s*['\"]([\w-]+)['\"]\s*\)|querySelector(?:All)?\(\s*['\"]#([\w-]+)['\"]\s*\)|\$\(\s*['\"]#([\w-]+)['\"]\s*\)"
)


def static_web_checks(folder: Path, files: list[str]) -> list[dict[str, Any]]:
    probs = []
    pages = [f for f in files if f.endswith((".html", ".htm"))]
    ids: set[str] = set()
    for page in pages:
        html = _read(folder, page)
        ids |= set(re.findall(r"\bid\s*=\s*[\"']([\w-]+)[\"']", html))
        for ref in re.findall(r"(?:src|href)\s*=\s*[\"']([^\"'#?]+)[\"']", html):
            if re.match(r"^(https?:|data:|mailto:|//|javascript:)", ref):
                if re.match(r"^(https?:)?//", ref) and ref.endswith((".js", ".css")):
                    probs.append(
                        _problem(
                            page,
                            f"{page} loads {ref} from the internet; use local files only.",
                        )
                    )
                continue
            if not (folder / Path(page).parent / ref).exists():
                probs.append(
                    _problem(
                        page,
                        f"{page} references '{ref}', which doesn't exist. Project files: {', '.join(files)}",
                    )
                )
    for page in pages:
        html = _read(folder, page)
        for f in files:
            if (
                f.endswith(".css")
                and len([x for x in files if x.endswith(".css")]) == 1
                and f not in html
            ):
                probs.append(
                    _problem(
                        page,
                        f'{page} never loads {f}. Add <link rel="stylesheet" href="{f}"> in <head>.',
                    )
                )
            if (
                f.endswith(".js")
                and len([x for x in files if x.endswith(".js")]) <= 3
                and f not in html
            ):
                probs.append(
                    _problem(
                        page,
                        f'{page} never loads {f}. Add <script src="{f}" defer></script> before </body>.',
                    )
                )
    # ids created in JS (el.id = 'x' or innerHTML with id="x") also count
    js = [f for f in files if f.endswith((".js", ".mjs"))]
    js_text = {f: _read(folder, f) for f in js}
    for t in js_text.values():
        ids |= set(re.findall(r"\.id\s*=\s*['\"]([\w-]+)['\"]", t))
        ids |= set(re.findall(r"\bid\s*=\s*\\?[\"']([\w-]+)\\?[\"']", t))
    all_js = "\n".join(js_text.values()) + "\n".join(_read(folder, p) for p in pages)
    for f, t in js_text.items():
        for name in re.findall(
            r"function\s+((?:init|start|setup|begin|main|run|play)\w*)\s*\(", t, re.I
        ):
            calls = len(re.findall(rf"\b{name}\b(?!\s*\()|\b{name}\s*\(", all_js))
            if calls <= 1:
                probs.append(
                    _problem(
                        f,
                        f"{f} defines {name}() but never calls it, so it never runs. Call {name}() once at the end of the script (after everything is defined).",
                    )
                )
    for f, t in js_text.items():
        code = re.sub(
            r"//[^\n]*|/\*.*?\*/|(['\"`])(?:\\.|(?!\1).)*\1", " ", t, flags=re.S
        )
        for name in sorted(
            set(re.findall(r"(?<![\w.$])([A-Za-z_$][\w$]*)\s*\(", code))
        ):
            if name in _JS_GLOBALS or len(name) < 3:
                continue
            n = re.escape(name)
            defined = re.search(
                rf"\bfunction\s*\*?\s*{n}\b|\b(?:const|let|var|class)\s+{n}\b|(?<![\w.$]){n}\s*(?::|=(?!=))|"
                rf"(?<![\w.$]){n}\s*\([^()]*\)\s*\{{|[(,]\s*{n}\s*[,)=]|\b{n}\s*=>",
                code,
            )
            if not defined and not re.search(rf"\b{n}\b", all_js.replace(t, "")):
                probs.append(
                    _problem(
                        f,
                        f"{f} calls {name}() but no {name} is defined anywhere and no library provides it. Define it, or remove those calls.",
                    )
                )
    if pages:
        for f, t in js_text.items():
            used = {a or b or c for a, b, c in _ID_USE.findall(t)}
            missing = sorted(used - ids)
            if missing:
                probs.append(
                    _problem(
                        f,
                        f"{f} uses element id(s) {', '.join('#' + m for m in missing)} that don't exist in the HTML. "
                        f"Ids that exist: {', '.join(sorted(ids)) or '(none)'}. Use those ids (or create the elements in JS).",
                    )
                )
    return probs


def browser_check(
    folder: Path, page: str, files: list[str], task: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """Load the page in headless Chrome and collect JS errors. ('', note) if the checker can't run."""
    uv = shutil.which("uv", path=_env()["PATH"])
    if not uv:
        return [], "browser check skipped (uv not found)"
    script = Path(__file__).with_name("code_browser_check.py")
    url = (folder / page).resolve().as_uri()
    code, out = run_cmd(
        [uv, "run", "-q", "--with", "playwright", "python", "-I", str(script), url],
        folder,
        90,
    )
    events = []
    for line in out.splitlines():
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
    if code != 0 and not events:
        return (
            [],
            f"browser check skipped ({out.strip().splitlines()[-1][:160] if out.strip() else 'no output'})",
        )
    probs = []
    seen = set()
    for e in events:
        if e["type"] == "canvas":
            name = f"canvas#{e['id']}" if e.get("id") else "the canvas"
            js = next((x for x in files if x.endswith(".js")), page)
            if e.get("blank"):
                probs.append(
                    _problem(
                        js,
                        (
                            f"{name} stays empty: nothing is ever drawn on it, even after clicking and pressing keys. "
                            "Make sure the drawing/game loop actually starts when the page loads (call your init/start function "
                            "at the end of the script) and draws with ctx = canvas.getContext('2d')."
                        ),
                    )
                )
            elif e.get("blank_at_start") and re.search(
                r"\b(game|animat\w*|chart|graph|draw\w*|visual\w*)\b", task, re.I
            ):
                probs.append(
                    _problem(
                        js,
                        (
                            f"When the page opens, {name} is completely empty (one flat color) until the user clicks a button. "
                            "Draw the initial scene right away and start the game/animation automatically on load "
                            "(or draw a 'Press any key to start' screen on the canvas and start on the first key press)."
                        ),
                    )
                )
            elif not e.get("changed") and re.search(
                r"\b(game|animat\w*|moving|motion|simulation|particles?)\b", task, re.I
            ):
                probs.append(
                    _problem(
                        js,
                        (
                            f"Nothing on {name} moves or changes over 2 seconds of play. Start the game loop when the page loads "
                            "(setInterval or requestAnimationFrame calling update() and draw()) so it runs without extra steps."
                        ),
                    )
                )
            continue
        if e["type"] == "summary":
            if not e.get("visible"):
                probs.append(
                    _problem(
                        page,
                        f"{page} shows nothing visible when opened (no text, canvas, buttons or inputs).",
                    )
                )
            continue
        text = e.get("text", "")
        if text in seen or "favicon" in text:
            continue
        seen.add(text)
        blob = f"{text}\n{e.get('stack', '')}\n{e.get('url', '')}:{e.get('line', '')}"
        f, line = _attribute(blob, folder, files)
        probs.append(
            _problem(
                f,
                f"In the browser: {text}"
                + (f"\n{e['stack']}" if e.get("stack") else ""),
                line,
            )
        )
    return probs[:6], "browser: loaded, clicked and pressed keys"


def check(
    folder: Path,
    stack: str,
    run: str,
    job: dict | None = None,
    task: str = "",
    examples: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Deterministic checks. Returns (problems, notes on what was checked)."""
    files = _files(folder)
    probs: list[dict[str, Any]] = []
    notes: list[str] = []
    py = _py()

    def live(msg: str) -> None:
        if job is not None:
            job["live"] = msg

    pyfiles = [f for f in files if f.endswith(".py")]
    for f in pyfiles:
        code, out = run_project([py, "-m", "py_compile", f], folder, 30)
        if code:
            fl, line = _attribute(out, folder, files)
            probs.append(_problem(fl or f, out, line))
    jsfiles = [f for f in files if f.endswith((".js", ".mjs", ".cjs"))]
    node = shutil.which("node", path=_env()["PATH"])
    if node:
        for f in jsfiles:
            code, out = run_project([node, "--check", f], folder, 30)
            if code:
                probs.append(_problem(f, out, _attribute(out, folder, files)[1]))
    for f in files:
        if f.endswith(".json"):
            try:
                json.loads(_read(folder, f))
            except ValueError as exc:
                probs.append(_problem(f, f"invalid JSON: {exc}"))
    if pyfiles or jsfiles:
        notes.append("syntax")
    if probs:
        return probs, notes  # fix syntax first; running broken code adds noise

    if (folder / "package.json").exists() and node:
        try:
            pkg = json.loads(_read(folder, "package.json"))
        except ValueError:
            pkg = {}
        if (pkg.get("dependencies") or pkg.get("devDependencies")) and not (
            folder / "node_modules"
        ).exists():
            live("npm install")
            code, out = run_project("npm install --no-audit --no-fund", folder, 300)
            if code:
                probs.append(
                    _problem("package.json", "npm install failed:\n" + out[-1500:])
                )
                return probs, notes
        if (
            "test" in (pkg.get("scripts") or {})
            and "no test specified" not in pkg["scripts"]["test"]
        ):
            live("npm test")
            code, out = run_project("npm test", folder, 120)
            notes.append("npm test")
            if code:
                f, line = _attribute(out, folder, files)
                probs.append(_problem(f, "npm test failed:\n" + out[-2000:], line))

    pages = [f for f in files if f.endswith((".html", ".htm"))]
    if stack == "web" or pages:
        probs += static_web_checks(folder, files)
        notes.append("references and element ids")
        main = "index.html" if "index.html" in pages else (pages[0] if pages else None)
        if main and not probs:
            live("Opening it in a headless browser")
            bp, note = browser_check(folder, main, files, task)
            probs += bp
            notes.append(note)

    tests = [f for f in pyfiles if Path(f).name.startswith("test")]
    if tests:
        live("Running tests")
        has_pytest = run_project([py, "-c", "import pytest"], folder, 20)[0] == 0
        cmd = (
            [py, "-m", "pytest", "-q", "-x"]
            if has_pytest
            else [py, "-m", "unittest", "-q"]
        )
        code, out = run_project(cmd, folder, 120)
        notes.append("tests")
        if code not in (0, 5, None):  # 5 = pytest found no tests
            f, line = _attribute(out, folder, files)
            probs.append(_problem(f, "Tests failed:\n" + out[-2500:], line))

    entry = None
    m = re.match(r"^\s*(python3?|node)\s+([\w./-]+\.(?:py|js|mjs))", run or "")
    if m and (folder / m.group(2)).exists():
        entry = m.group(2)
    elif stack == "python" and "main.py" in files:
        entry = "main.py"
    elif stack == "node" and "main.js" in files:
        entry = "main.js"
    if entry:
        src = _read(folder, entry)
        gui = re.search(
            r"^\s*(import|from)\s+(tkinter|pygame|turtle|PyQt\w*|kivy|arcade)\b",
            src,
            re.M,
        )
        if gui:
            # Don't pop windows on the user's screen: just make sure it imports.
            code, out = run_project(
                [py, "-c", f"import ast,sys; ast.parse(open({entry!r}).read())"],
                folder,
                20,
            )
            notes.append(f"{entry} (GUI, not launched)")
        else:
            live(f"Running {entry}")
            cmd = [py, entry] if entry.endswith(".py") else [node or "node", entry]
            code, out = run_project(cmd, folder, 8)
            notes.append(f"ran {entry}")
            crashed = code not in (0, None) and not re.search(
                r"EOFError|KeyboardInterrupt", out
            )
            if crashed and re.search(r"Traceback|Error|error:|Exception", out):
                f, line = _attribute(out, folder, files)
                probs.append(
                    _problem(
                        f or entry,
                        f"Running `{' '.join(Path(c).name if i == 0 else c for i, c in enumerate(cmd))}` crashed:\n{out[-2500:]}",
                        line,
                    )
                )
    if examples and not probs:
        live("Running the example commands")
        probs += run_examples(folder, examples, files)
        notes.append(
            f"{len(examples)} example command{'s' if len(examples) != 1 else ''}"
        )
    return probs, notes


_BAD_OUTPUT = re.compile(
    r"Traceback \(most recent call last\)|Unexpected error|^\w*Error: |error: |Exception: |cannot access local variable|is not defined",
    re.M,
)


def run_examples(
    folder: Path, examples: list[str], files: list[str]
) -> list[dict[str, Any]]:
    """Run the plan's example commands, in order, in a scratch copy (so test data doesn't land in the project)."""
    import tempfile

    probs: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / folder.name
        shutil.copytree(
            folder,
            work,
            ignore=shutil.ignore_patterns(".git", "node_modules", STATE_DIR),
            symlinks=True,
        )
        if (folder / "node_modules").exists():
            (work / "node_modules").symlink_to(folder / "node_modules")
        transcript = []
        for ex in examples:
            argv = ex.split()
            argv[0] = (
                _py()
                if argv[0].startswith("python")
                else (shutil.which("node", path=_env()["PATH"]) or "node")
            )
            try:
                import shlex

                argv = [argv[0], *shlex.split(ex)[1:]]
            except ValueError:
                pass
            code, out = run_project(argv, work, 15)
            transcript.append(f"$ {ex}\n{out.strip()[:600]}")
            bad = code not in (0, None) or _BAD_OUTPUT.search(out)
            if bad:
                text = out.replace(str(work.resolve()), str(folder.resolve())).replace(
                    str(work), str(folder)
                )
                f, line = _attribute(text, folder, files)
                probs.append(
                    _problem(
                        f,
                        f"The command `{ex}` failed (exit code {code}):\n{text[-1800:]}\n\nAll commands so far:\n"
                        + "\n".join(transcript)[-1500:],
                        line,
                    )
                )
                break
    return probs


# -- fix ------------------------------------------------------------------------------------


_HINTS = [
    (
        r"(\w+)\.(fillRect|fillStyle|strokeRect|beginPath|arc|fillText|clearRect|drawImage|moveTo|lineTo)\b.*not a function|"
        r"\b(fillRect|clearRect|beginPath|fillText|drawImage)\b is not a function",
        "Drawing methods live on the 2D context, not the canvas: const ctx = canvas.getContext('2d'); then ctx.fillRect(...), ctx.fillStyle = ...; use ctx everywhere you draw.",
    ),
    (
        r"Cannot read properties of (null|undefined) \(reading '(addEventListener|textContent|innerHTML|getContext|style|value|appendChild|classList)'\)",
        "An element lookup returned null: the id doesn't exist in the HTML or is misspelled. Use only the ids listed in the HTML.",
    ),
    (
        r"(\w+) is not defined",
        "A name is used before it is declared (or misspelled). Declare it with const/let/function at the top level, or fix the spelling.",
    ),
    (
        r"Cannot access '(\w+)' before initialization",
        "A const/let is used before its line runs. Move the declaration above its first use.",
    ),
    (
        r"Identifier '(\w+)' has already been declared",
        "The same name is declared twice. Remove the duplicate declaration.",
    ),
    (
        r"is not a function",
        "Something is called like a function but isn't one. Check the name and what it holds.",
    ),
    (
        r"Unexpected token|Unexpected end of input|missing \) after",
        "Syntax error: check brackets, braces and parentheses are balanced and every string is closed.",
    ),
    (
        r"ModuleNotFoundError: No module named '(\w+)'",
        "That module isn't installed. Use the Python standard library instead, or a module from this project.",
    ),
    (r"IndentationError|TabError", "Fix the indentation: 4 spaces per level, no tabs."),
    (
        r"NameError: name '(\w+)' is not defined",
        "Define it before use, import it, or fix the spelling.",
    ),
    (
        r"AttributeError: '(\w+)' object has no attribute '(\w+)'",
        "That object doesn't have that attribute; check the class definition and the name.",
    ),
    (
        r"TypeError: .* takes (\d+) positional argument",
        "A function is called with the wrong number of arguments; match the call to the definition.",
    ),
]


def hint_for(message: str) -> str:
    for pat, hint in _HINTS:
        if re.search(pat, message):
            return "HINT: " + hint
    return ""


def auto_fix(folder: Path, files: list[str], probs: list[dict[str, Any]]) -> list[str]:
    """Fix what code can fix without the model. Returns the files changed."""
    changed = []
    for p in probs:
        m = re.match(r"(\S+) never loads (\S+)\.", p["message"])
        if not m or not (folder / m.group(1)).exists():
            continue
        page, ref = m.group(1), m.group(2)
        html = _read(folder, page)
        if ref.endswith(".css"):
            tag = f'    <link rel="stylesheet" href="{ref}">\n'
            html = (
                re.sub(r"(</head>)", tag + r"\1", html, count=1, flags=re.I)
                if re.search("</head>", html, re.I)
                else tag + html
            )
        else:
            tag = f'    <script src="{ref}" defer></script>\n'
            html = (
                re.sub(r"(</body>)", tag + r"\1", html, count=1, flags=re.I)
                if re.search("</body>", html, re.I)
                else html + tag
            )
        (folder / page).write_text(html, encoding="utf-8")
        changed.append(page)
    for p in probs:
        f = p.get("file") or ""
        m = re.search(r"defines (\w+)\(\) but never calls it", p["message"])
        if m and (folder / f).exists():
            js = _read(folder, f).rstrip()
            call = f"{m.group(1)}();"
            tail = re.search(
                r"\n(\s*)\}\)\(\)\s*;?\s*$", js
            )  # inside a trailing IIFE: call it in there
            js = (
                (
                    js[: tail.start()]
                    + f"\n{tail.group(1)}    {call}"
                    + js[tail.start() :]
                )
                if tail
                else js + f"\n\n{call}"
            )
            (folder / f).write_text(js + "\n", encoding="utf-8")
            changed.append(f)
        m = re.search(
            r"uses element id\(s\) (.+?) that don't exist in the HTML\. Ids that exist: (.*?)\.",
            p["message"],
        )
        if m and (folder / f).exists():
            import difflib

            missing = [x.strip().lstrip("#") for x in m.group(1).split(",")]
            have = [
                x.strip()
                for x in m.group(2).split(",")
                if x.strip() and x.strip() != "(none)"
            ]
            js = _read(folder, f)
            pages = [x for x in files if x.endswith((".html", ".htm"))]
            add = []
            for mid in missing:
                close = difflib.get_close_matches(mid, have, n=1, cutoff=0.75)
                if close:  # 'restartBtn' vs 'restart-btn': use the real id
                    js = re.sub(
                        rf"(['\"]#?){re.escape(mid)}(['\"])", rf"\g<1>{close[0]}\2", js
                    )
                else:  # create the element so the script finds it
                    tag = (
                        "canvas"
                        if re.search(
                            rf"{re.escape(mid)}['\"]\s*\)\s*\.getContext|{re.escape(mid)}\W+getContext",
                            js,
                        )
                        else (
                            "button" if re.search(r"btn|button", mid, re.I) else "div"
                        )
                    )
                    add.append(f'<{tag} id="{mid}"></{tag}>')
            (folder / f).write_text(js, encoding="utf-8")
            changed.append(f)
            if add and pages:
                html = _read(folder, pages[0])
                block = "    " + "\n    ".join(add) + "\n"
                html = (
                    re.sub(
                        r"(<script\b[^>]*src=)",
                        block.replace("\\", "\\\\") + r"    \1",
                        html,
                        count=1,
                        flags=re.I,
                    )
                    if re.search(r"<script\b[^>]*src=", html, re.I)
                    else html.replace("</body>", block + "</body>")
                )
                (folder / pages[0]).write_text(html, encoding="utf-8")
                changed.append(pages[0])
    return changed


_STDLIB = set(
    "argparse json os sys re datetime time random math csv collections itertools functools pathlib shutil subprocess "
    "string textwrap typing uuid hashlib statistics decimal fractions sqlite3 logging getpass calendar copy dataclasses "
    "enum glob tempfile urllib http socket threading queue heapq bisect pprint secrets base64 zipfile io".split()
)
_FROM_IMPORTS = {
    "Path": "pathlib",
    "datetime": "datetime",
    "date": "datetime",
    "timedelta": "datetime",
    "defaultdict": "collections",
    "Counter": "collections",
    "namedtuple": "collections",
    "deque": "collections",
    "dataclass": "dataclasses",
}


def fix_imports(folder: Path, probs: list[dict[str, Any]]) -> list[str]:
    changed = []
    for p in probs:
        m = re.search(r"NameError: name '(\w+)' is not defined", p["message"])
        f = p.get("file") or ""
        if not m or not f.endswith(".py") or not (folder / f).exists():
            continue
        name = m.group(1)
        if name in _STDLIB:
            line = f"import {name}"
        elif name in _FROM_IMPORTS:
            line = f"from {_FROM_IMPORTS[name]} import {name}"
        else:
            continue
        src = _read(folder, f)
        if re.search(rf"^\s*{re.escape(line)}\s*$", src, re.M):
            continue
        lines = src.splitlines()
        at = 0
        for i, ln in enumerate(
            lines[:60]
        ):  # after the shebang/docstring/existing imports
            if re.match(r"(import |from \S+ import )", ln) or ln.startswith("#!"):
                at = i + 1
        lines.insert(at, line)
        (folder / f).write_text("\n".join(lines) + "\n", encoding="utf-8")
        p["message"] = "auto-fixed: " + p["message"]
        changed.append(f)
    return changed


_AUTO = re.compile(
    r"^auto-fixed: |\S+ never loads |defines \w+\(\) but never calls it|uses element id\(s\) .+ that don't exist in the HTML"
)


def enclosing_block(text: str, line: int, lang: str) -> tuple[int, int] | None:
    """(start, end) 0-based inclusive line range of the function around `line`, or None."""
    lines = text.splitlines()
    i = min(max(line - 1, 0), len(lines) - 1) if lines else -1
    if i < 0:
        return None
    if lang == "py":
        for st in range(i, -1, -1):
            m = re.match(r"(\s*)(async\s+)?def\s", lines[st])
            if m:
                ind = len(m.group(1))
                end = st
                for j in range(st + 1, len(lines)):
                    if (
                        lines[j].strip()
                        and len(lines[j]) - len(lines[j].lstrip()) <= ind
                    ):
                        break
                    end = j
                while end > st and not lines[end].strip():
                    end -= 1
                return (st, end) if end >= i else None
        return None
    start_pat = re.compile(
        r"^\s*(?:async\s+)?function\b|^\s*(?:const|let|var)\s+\w+\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|\w+\s*=>)|^\s*(?!(?:if|for|while|switch|catch|with|else|return)\b)\w+\s*\([^)]*\)\s*\{\s*$"
    )
    for st in range(i, -1, -1):
        if not start_pat.search(lines[st]):
            continue
        depth, seen = 0, False
        for j in range(st, len(lines)):
            code = re.sub(r"(['\"`])(?:\\.|(?!\1).)*\1|//.*", "", lines[j])
            depth += code.count("{") - code.count("}")
            seen = seen or "{" in code
            if seen and depth <= 0:
                return (st, j) if j >= i else None
        return None
    return None


def fix_block(
    llm: LLM, job: dict, folder: Path, path: str, task: str, errors: str, line: int
) -> bool:
    """Rewrite only the function around the error. True if it applied and still parses."""
    lang = (
        "py" if path.endswith(".py") else "js" if path.endswith((".js", ".mjs")) else ""
    )
    text = _read(folder, path)
    if not lang or len(text.splitlines()) < 60:
        return False
    rng = enclosing_block(text, line, lang)
    if not rng or rng[1] - rng[0] > 0.6 * len(text.splitlines()):
        return False
    _step(job, "fix", f"Patching only lines {rng[0] + 1}-{rng[1] + 1} of {path}")
    lines = text.splitlines()
    block = "\n".join(lines[rng[0] : rng[1] + 1])
    outline = ", ".join(re.findall(r"(?:function|def|class)\s+(\w+)", text)[:60])
    ask = (
        f"REQUEST: {task}\nFILE: {path} (other functions in it: {outline})\n\n"
        f"PROBLEM:\n{errors}\n\nTHE FUNCTION WITH THE BUG (lines {rng[0] + 1}-{rng[1] + 1}):\n"
        f"```{_LANG.get(Path(path).suffix, '')}\n{block}\n```\n\n"
        "Return ONLY this function, corrected, in one code block. Same name and signature; nothing else."
    )
    out, _ = llm.chat(WRITE_SYSTEM, ask, max_tokens=max(800, len(block) // 2 + 600))
    new = extract_code(out, path).rstrip("\n")
    if len(new.strip()) < 10 or new.strip() == block.strip():
        return False
    candidate = (
        "\n".join(lines[: rng[0]] + new.splitlines() + lines[rng[1] + 1 :]) + "\n"
    )
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=Path(path).suffix, delete=False) as t:
        t.write(candidate)
    try:
        cmd = (
            [_py(), "-m", "py_compile", t.name]
            if lang == "py"
            else [
                shutil.which("node", path=_env()["PATH"]) or "node",
                "--check",
                t.name,
            ]
        )
        ok = run_cmd(cmd, folder, 30)[0] == 0
    finally:
        os.unlink(t.name)
    if ok:
        (folder / path).write_text(candidate, encoding="utf-8")
    return ok


def _with_line(folder: Path, p: dict[str, Any]) -> str:
    msg = p["message"]
    if p.get("file") and p.get("line"):
        lines = _read(folder, p["file"]).splitlines()
        n = p["line"]
        if 0 < n <= len(lines):
            msg += f"\n(line {n} of {p['file']} is: {lines[n - 1].strip()[:200]})"
    hint = hint_for(p["message"])
    return msg + ("\n" + hint if hint else "")


def reexamples(llm: LLM, folder: Path, the_plan: dict, task: str) -> list[str]:
    entry = the_plan["entry"]
    runner = (
        _py()
        if entry.endswith(".py")
        else (shutil.which("node", path=_env()["PATH"]) or "node")
    )
    _, helptext = run_project([runner, entry, "--help"], folder, 15)
    sub = re.findall(r"\{([\w,-]+)\}", helptext)
    for name in (sub[0].split(",") if sub else [])[:6]:
        helptext += "\n" + run_project([runner, entry, name, "--help"], folder, 15)[1]
    schema = {
        "type": "object",
        "properties": {"examples": {"type": "array", "items": {"type": "string"}}},
        "required": ["examples"],
    }
    prefix = "python3" if entry.endswith(".py") else "node"
    got = llm.json(
        "You write test commands for a command-line program. Reply with JSON only.",
        f"REQUEST: {task}\n\nThe program's help output:\n{helptext[:3000]}\n\n"
        f"Write 2-5 commands that exercise every feature in order, exactly matching this interface, each starting with "
        f"'{prefix} {entry}'. Put \"double quotes\" around values with spaces.",
        schema,
        max_tokens=500,
    )
    fixed = fix_plan(
        {
            "files": [{"path": entry, "action": "modify", "purpose": ""}],
            "examples": got.get("examples") or [],
            "run": the_plan["run"],
        },
        folder,
        task,
        _files(folder),
        {"stack": the_plan["stack"]},
    )
    return fixed["examples"]


def pick_file(
    llm: LLM, folder: Path, problem: dict[str, Any], candidates: list[str]
) -> str | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    schema = {
        "type": "object",
        "properties": {"file": {"type": "string", "enum": candidates}},
        "required": ["file"],
    }
    got = llm.json(
        "You find which file causes a bug. Reply with JSON only.",
        f"Problem:\n{problem['message'][:1500]}\n\nFiles: {', '.join(candidates)}\nWhich ONE file should be changed to fix it?",
        schema,
        max_tokens=60,
    ).get("file")
    return got if got in candidates else candidates[0]


# -- the job ----------------------------------------------------------------------------------


def _step(job: dict, kind: str, text: str) -> None:
    h._step(job, kind, text)


def _git(folder: Path, *args: str) -> tuple[int | None, str]:
    return run_cmd(["git", *args], folder, 60)


def _commit(folder: Path, message: str, paths: list[str]) -> str:
    if not shutil.which("git"):
        return ""
    if not (folder / ".git").exists():
        _git(folder, "init", "-q")
    gi = folder / ".gitignore"
    have = gi.read_text() if gi.exists() else ""
    need = [
        x
        for x in (".ultron/", "node_modules/", "__pycache__/", ".DS_Store", ".venv/")
        if x not in have.split()
    ]
    if need:
        gi.write_text(
            have
            + ("" if not have or have.endswith("\n") else "\n")
            + "\n".join(need)
            + "\n"
        )
        paths = [*paths, ".gitignore"]
    existing = [p for p in dict.fromkeys(paths) if (folder / p).exists()]
    deleted = [p for p in dict.fromkeys(paths) if not (folder / p).exists()]
    if existing:
        _git(folder, "add", "--", *existing)
    if deleted:
        _git(folder, "rm", "-q", "--cached", "--ignore-unmatch", "--", *deleted)
    who = []
    if _git(folder, "config", "user.email")[0] != 0:
        who = ["-c", "user.name=Ultron", "-c", "user.email=ultron@localhost"]
    code, _ = run_cmd(["git", *who, "commit", "-q", "-m", message[:200]], folder, 60)
    if code == 0:
        return _git(folder, "rev-parse", "--short", "HEAD")[1].strip()
    return ""


def run(job: dict, folder: Path) -> str:
    """Build/change the project in `folder` for job['task']. Returns the summary."""
    task = job["task"]
    llm = LLM()
    folder.mkdir(parents=True, exist_ok=True)
    state = load_state(folder)
    is_new = not _files(folder)
    job["engine"] = "forge"

    # 1. PLAN
    job["stage"] = "plan"
    job["live"] = "Planning"
    _step(
        job,
        "plan",
        "Planning"
        + (
            " the project"
            if is_new
            else f" the change ({len(state.get('history', []))} earlier requests in context)"
        ),
    )
    the_plan = plan(llm, folder, task, state)
    names = ", ".join(
        f"{f['path']}{'' if f['action'] == 'create' else ' (' + f['action'] + ')'}"
        for f in the_plan["files"]
    )
    _step(
        job,
        "plan",
        f"{the_plan['stack']}: {the_plan['summary'][:200]} | files: {names}",
    )
    if not the_plan["files"]:
        raise RuntimeError("the model couldn't plan any files for this")

    # 2. WRITE
    job["stage"] = "write"
    written: dict[str, str] = {}
    touched: list[str] = []
    for f in the_plan["files"]:
        path = f["path"]
        target = folder / path
        if f["action"] == "delete":
            if target.is_file():
                target.unlink()
                touched.append(path)
                _step(job, "write", f"Deleted {path}")
            continue
        _step(
            job,
            "write",
            f"{'Editing' if f['action'] == 'modify' else 'Writing'} {path}",
        )
        old = _read(folder, path) if f["action"] == "modify" else ""
        body, note, best = "", "", ""
        for attempt in range(3):
            try:
                body = write_file(llm, job, folder, task, the_plan, f, written, note)
            except _CutOff as cut:
                body = cut.body
                note = f"Your last answer was cut off. Write a shorter but complete version of {path} (under 300 lines)."
                continue
            bad = looks_valid(path, body, old)
            if not bad:
                break
            if bad.startswith("it doesn't compile") and not best:
                best = body  # keep it: the fix loop can still repair a near miss
            note = f"Your last answer was rejected: {bad}."
            _step(job, "fix", f"Rewriting {path}: {bad[:180]}")
            body = ""
        body = body or best
        if not body.strip():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        written[path] = body
        touched.append(path)
        if path not in job["files"]:
            job["files"].append(path)

    # 3+4. CHECK and FIX. Earlier requests' example commands run too, as regression tests.
    examples = list(
        dict.fromkeys([*the_plan.get("examples", []), *state.get("examples", [])])
    )[:10]
    if examples:
        _step(job, "plan", "Tests: " + " · ".join(examples[:5]))
    remaining: list[dict[str, Any]] = []
    notes: list[str] = []
    rounds = fix_rounds()
    stuck: dict[str, int] = {}
    for rnd in range(rounds + 1):
        job["stage"] = "check"
        job["live"] = "Checking"
        _step(job, "check", "Checking" + (f" again (round {rnd + 1})" if rnd else ""))
        probs, notes = check(
            folder, the_plan["stack"], the_plan["run"], job, task, examples
        )
        fixed = auto_fix(folder, _files(folder), probs) + fix_imports(folder, probs)
        if fixed:  # code-only fixes cost nothing: apply them and look again
            _step(
                job,
                "fix",
                f"Auto-fixed {', '.join(sorted(set(fixed)))} (no model needed)",
            )
            touched.extend(x for x in dict.fromkeys(fixed) if x not in touched)
            probs, notes = check(
                folder, the_plan["stack"], the_plan["run"], job, task, examples
            )
        if not probs:
            _step(job, "check", "All checks passed: " + ", ".join(notes))
            remaining = []
            break
        remaining = probs
        for p in probs[:4]:
            _step(job, "error", f"{p['file'] or '?'}: {headline(p['message'])}")
        if rnd == rounds:
            break
        job["stage"] = "fix"
        usage = next(
            (
                p
                for p in probs
                if re.search(r"The command `.+` failed \(exit code 2\)", p["message"])
                and "usage:" in p["message"]
            ),
            None,
        )
        if usage and the_plan.get("entry") and rnd >= 1:
            # The program runs but its interface differs from the examples: fix the tests, not the code.
            new = reexamples(llm, folder, the_plan, task)
            if new and new != examples:
                examples = new
                _step(
                    job,
                    "fix",
                    "Updated the test commands to the program's real interface: "
                    + " · ".join(examples[:4]),
                )
                continue
        files_now = [x for x in _files(folder) if _is_text(x)]
        by_file: dict[str, list[dict[str, Any]]] = {}
        for p in probs:
            f = (
                p["file"]
                if p["file"] in files_now
                else pick_file(
                    llm,
                    folder,
                    p,
                    [x for x in files_now if not x.endswith((".md", ".gitignore"))],
                )
            )
            if f:
                by_file.setdefault(f, []).append(p)
        for path, plist in list(by_file.items())[:3]:
            stuck[path] = stuck.get(path, 0) + 1
            _step(job, "fix", f"Fixing {path}: {headline(plist[0]['message'])[:160]}")
            errors = "\n\n".join(_with_line(folder, p) for p in plist[:4])
            entry = next(
                (x for x in the_plan["files"] if x["path"] == path),
                {"path": path, "action": "modify", "purpose": ""},
            )
            note = (
                f"FIX THESE PROBLEMS in {path} (found by actually running/checking the project):\n{errors}\n\n"
                "Return the complete corrected file. Change what's needed to fix the problems; keep everything else."
            )
            if stuck[path] >= 3:
                note += "\nEarlier fixes didn't work. Rethink this part and rewrite it more simply."
            lined = next((p for p in plist if p.get("line")), None)
            if (
                lined
                and stuck[path] < 2
                and len(plist) == 1
                and fix_block(llm, job, folder, path, task, errors, lined["line"])
            ):
                if path not in touched:
                    touched.append(path)
                continue
            old = _read(folder, path)
            fresh = stuck[path] >= 3 or bool(
                looks_valid(path, old)
            )  # patching isn't working: start the file over
            if fresh:
                _step(job, "fix", f"Rewriting {path} from scratch")
                note = f"Problems the previous version had (avoid them):\n{errors}"
            body = ""
            for _ in range(3):
                try:
                    body = write_file(
                        llm,
                        job,
                        folder,
                        task,
                        the_plan,
                        {**entry, "action": "create" if fresh else "modify"},
                        written,
                        note,
                    )
                except _CutOff as cut:
                    body = cut.body
                bad = looks_valid(path, body, "" if fresh else old)
                if not bad:
                    break
                note += f"\nYour last answer was rejected: {bad}."
                body = ""
            if not body or body.strip() == old.strip():
                continue
            (folder / path).write_text(body, encoding="utf-8")
            written[path] = body
            if path not in touched:
                touched.append(path)
            if path not in job["files"]:
                job["files"].append(path)

    # 5. SAVE
    job["stage"] = "done"
    job["live"] = ""
    purposes = state.get("files", {})
    for f in the_plan["files"]:
        if f["action"] == "delete":
            purposes.pop(f["path"], None)
        elif f["purpose"]:
            purposes[f["path"]] = f["purpose"]
    ok = not remaining
    result = (
        "done, checks passed"
        if ok
        else f"done with {len(remaining)} problem(s) left: "
        + "; ".join(headline(p["message"])[:120] for p in remaining[:3])
    )
    if ok:
        state["examples"] = examples
    state.update(
        name=state.get("name") or folder.name,
        stack=the_plan["stack"],
        run=the_plan["run"],
        summary=state.get("summary") or the_plan["summary"],
        files={k: v for k, v in purposes.items() if (folder / k).exists()},
        created=state.get("created") or time.time(),
    )
    state.setdefault("history", []).append(
        {
            "task": task[:500],
            "when": time.strftime("%Y-%m-%d %H:%M"),
            "files": touched,
            "plan": the_plan["summary"],
            "result": result,
        }
    )
    save_state(folder, state)
    sha = _commit(folder, f"ultron: {task}", touched)
    job["run"] = the_plan["run"]
    job["checks"] = {
        "ok": ok,
        "notes": notes,
        "problems": [p["message"][:300] for p in remaining[:5]],
    }
    _step(
        job,
        "done",
        f"{'Done' if ok else 'Done (with problems left)'}"
        + (f", committed {sha}" if sha else "")
        + f" · {llm.calls} model calls, {llm.tokens} tokens",
    )
    files = ", ".join(touched[:10])
    if ok:
        summary = f"{the_plan['summary'].rstrip('.')}. Files: {files}. Checked: {', '.join(n for n in notes if 'skipped' not in n)}. Run it with: {the_plan['run']}"
    else:
        summary = (
            f"{the_plan['summary'].rstrip('.')}. Files: {files}. Still failing after {rounds} fix rounds: "
            + "; ".join(headline(p["message"])[:140] for p in remaining[:2])
            + f". Ask me to fix it, or run: {the_plan['run']}"
        )
    return summary
