"""Full-access mode, persistent agent memory and the symbol index."""

from __future__ import annotations

from pathlib import Path

import pytest

from ultron.server import agent_memory, code_index, coding, coding_harness
from ultron.server.workspace_mcp import ToolError, call_tool, tools


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_AGENT_MEMORY", str(tmp_path / "mem" / "memory.db"))
    monkeypatch.delenv("ULTRON_CODE_FULL_ACCESS", raising=False)


# -- memory ------------------------------------------------------------------------


def test_remember_recall_and_replace_by_key(tmp_path):
    scope = agent_memory.scope_for(tmp_path)
    agent_memory.remember(scope, "Run with: python3 main.py --port 9000", key="run")
    agent_memory.remember(
        agent_memory.GLOBAL, "User prefers tabs over spaces", key="style"
    )
    agent_memory.remember(scope, "Run with: uv run app", key="run")  # replaces
    hits = agent_memory.recall("run", [scope, agent_memory.GLOBAL])
    texts = [h["text"] for h in hits]
    assert "Run with: uv run app" in texts and not any("9000" in t for t in texts)
    assert any("tabs" in t for t in texts)  # global notes are visible in projects
    brief = agent_memory.brief(tmp_path, "how do I run it")
    assert "uv run app" in brief and "global" in brief


def test_memory_tools_via_workspace(tmp_path):
    root = tmp_path.resolve()
    out = call_tool(root, "remember", {"text": "Uses Flask + SQLite", "key": "stack"})
    assert out.startswith("Saved note #")
    assert "Flask" in call_tool(root, "recall", {"query": "flask"})
    nid = int(out.split("#")[1].split()[0])
    assert call_tool(root, "forget", {"id": nid}) == "Deleted."
    assert "Flask" not in call_tool(root, "recall", {"query": "flask"})


# -- symbol index ------------------------------------------------------------------


def _project(root: Path) -> None:
    (root / "app").mkdir(parents=True)
    (root / "app" / "core.py").write_text(
        'MAX_ITEMS = 5\n\nclass Cart:\n    """A shopping cart."""\n\n'
        "    def add(self, item, qty=1):\n        return qty\n\n"
        "def total(cart, tax=0.1):\n    return 0\n"
    )
    (root / "web.js").write_text(
        "export function render(el, data) {\n  return el\n}\n"
        "const handler = async (req) => req\nclass View {}\n"
    )


def test_repo_map_and_find_symbol(tmp_path):
    root = tmp_path.resolve()
    _project(root)
    m = code_index.repo_map(root)
    assert (
        "app/core.py" in m
        and "class Cart" in m
        and "method add(self, item, qty=1)" in m
    )
    assert "function render(el, data)" in m and "const handler" in m
    found = code_index.find_symbol(root, "total")
    assert "app/core.py:9" in found and "def total(cart, tax=0.1)" in found
    assert "A shopping cart" in code_index.find_symbol(root, "Cart")


def test_index_follows_edits(tmp_path):
    root = tmp_path.resolve()
    _project(root)
    code_index.repo_map(root)
    (root / "app" / "core.py").write_text("def checkout():\n    pass\n")
    import os

    os.utime(root / "app" / "core.py", (1, 2))  # force a different mtime
    m = code_index.repo_map(root)
    assert "checkout" in m and "Cart" not in m


def test_search_code(tmp_path):
    root = tmp_path.resolve()
    _project(root)
    out = code_index.search_code(root, r"def \w+\(cart")
    assert "app/core.py:9" in out


# -- full access ---------------------------------------------------------------------


def test_restricted_by_default(tmp_path):
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    with pytest.raises(ToolError):
        call_tool(
            root, "write_file", {"path": str(tmp_path / "outside.txt"), "content": "x"}
        )
    with pytest.raises(ToolError):
        call_tool(root, "run_command", {"command": "pkill -0 nothing-here"})


def test_full_access_lifts_jail_denylist_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    monkeypatch.setenv("SOME_USER_VAR", "visible")
    root = (tmp_path / "proj").resolve()
    root.mkdir()
    outside = tmp_path / "outside.txt"
    call_tool(root, "write_file", {"path": str(outside), "content": "hi"})
    assert outside.read_text() == "hi"
    assert "hi" == call_tool(root, "read_file", {"path": str(outside)})
    out = call_tool(
        root,
        "run_command",
        {"command": "echo $SOME_USER_VAR; pkill -0 nothing-here-xyz; true"},
    )
    assert out.startswith("exit code 0") and "visible" in out
    run_tool = next(t for t in tools() if t["name"] == "run_command")
    assert "Full access" in run_tool["description"]


def test_full_access_background_process_survives(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    root = tmp_path.resolve()
    call_tool(
        root, "run_command", {"command": "(sleep 1; touch survived) &", "timeout": 10}
    )
    import time

    time.sleep(2)
    assert (root / "survived").exists()


def test_full_access_folder_and_no_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    assert (
        coding_harness.resolve_folder("/tmp/ultron-x")
        == Path("/tmp/ultron-x").resolve()
    )
    with pytest.raises(coding_harness.FolderError):
        coding_harness.resolve_folder("/")
    started = {}

    def fake_start(folder, task, conv=""):
        started.update(folder=folder, task=task)
        return {"folder_short": str(folder)}

    monkeypatch.setattr(coding_harness, "start_job", fake_start)
    out = coding.run(
        "build_code", {"folder": str(tmp_path / "p"), "task": "make it"}, ""
    )
    assert isinstance(out, str) and out.startswith("On it.")
    assert started["task"] == "make it"


def test_delete_never_removes_root_or_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    with pytest.raises(ToolError):
        call_tool(tmp_path.resolve(), "delete_path", {"path": "/"})
    with pytest.raises(ToolError):
        call_tool(tmp_path.resolve(), "delete_path", {"path": str(Path.home())})
