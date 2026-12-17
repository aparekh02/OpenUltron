"""Forge coding engine: plan fix-ups, code extraction, deterministic checks/auto-fixes, state and follow-ups."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ultron.server import code_pipeline as cp


def test_extract_and_salvage():
    assert (
        cp.extract_code("```js\nlet a = 1;\n```\nhope this helps", "script.js")
        == "let a = 1;\n"
    )
    assert (
        cp.extract_code(
            "```javascript\n<script>\nlet a=1;\n</script>\n```", "script.js"
        )
        == "let a=1;\n"
    )
    page = "<!DOCTYPE html><html><style>a{}</style><script>let x=2;</script></html>"
    assert cp.extract_code(page, "script.js") == "let x=2;\n"
    assert (
        cp.extract_code("```css\nbody{}\n", "style.css") == "body{}\n"
    )  # cut-off fence
    assert (
        cp.extract_code("```html\nindex.html\n<p>hi</p>\n```", "index.html")
        == "<p>hi</p>\n"
    )


def test_looks_valid():
    assert cp.looks_valid("script.js", "<!DOCTYPE html><html><body></body></html>")
    assert cp.looks_valid("a.py", "")
    assert cp.looks_valid(
        "a.py", "def f():\n    # ... rest of the code stays the same\n    pass\n"
    )
    assert cp.looks_valid("a.py", "x = 1\n" * 3, old="y = 2\n" * 400)
    assert cp.looks_valid("data.json", "{bad json") is not None
    assert cp.looks_valid("script.js", "const a = 1;\nconsole.log(a);\n") is None


def test_fix_plan_new_web_project(tmp_path):
    raw = {
        "summary": "snake",
        "stack": "python",  # small models mislabel; file names win
        "files": [
            {"path": "/abs/snake/game.html", "action": "create", "purpose": "page"},
            {"path": "../evil.js", "action": "create", "purpose": "x"},
            {"path": "snake/script.js", "action": "create", "purpose": "logic"},
        ],
        "run": "",
    }
    folder = tmp_path / "snake"
    folder.mkdir()
    plan = cp.fix_plan(raw, folder, "build a snake game", [], {})
    paths = [f["path"] for f in plan["files"]]
    assert plan["stack"] == "web"
    assert paths[:3] == ["index.html", "style.css", "script.js"]  # preset, HTML first
    assert "../evil.js" not in paths and not any(p.startswith("/") for p in paths)
    assert plan["run"] == "open index.html"


def test_fix_plan_existing_project(tmp_path):
    (tmp_path / "main.py").write_text("print(1)\n")
    raw = {
        "summary": "x",
        "stack": "web",
        "files": [{"path": "main.py", "action": "create", "purpose": "p"}],
        "run": "",
    }
    plan = cp.fix_plan(
        raw,
        tmp_path,
        "add a flag",
        ["main.py"],
        {"stack": "python", "run": "python3 main.py"},
    )
    assert plan["stack"] == "python" and plan["files"] == [
        {"path": "main.py", "action": "modify", "purpose": "p"}
    ]
    empty = cp.fix_plan({}, tmp_path, "add a flag", ["main.py"], {})
    assert empty["files"][0]["path"] == "main.py"


def _web(tmp_path, html, js):
    (tmp_path / "index.html").write_text(html)
    (tmp_path / "script.js").write_text(js)
    (tmp_path / "style.css").write_text("body{}")
    return cp._files(tmp_path)


def test_static_web_checks_and_auto_fix(tmp_path):
    files = _web(
        tmp_path,
        '<html><head></head><body><canvas id="game"></canvas><button id="restart-btn">R</button></body></html>',
        "const c = document.getElementById('game');\n"
        "document.getElementById('restartBtn').onclick = () => {};\n"
        "document.getElementById('hint').textContent = 'x';\n"
        "function startGame() { c.getContext('2d'); }\n",
    )
    probs = cp.static_web_checks(tmp_path, files)
    text = " | ".join(p["message"] for p in probs)
    assert "never loads style.css" in text and "never loads script.js" in text
    assert "#restartBtn" in text and "#hint" in text
    assert "startGame() but never calls it" in text
    changed = cp.auto_fix(tmp_path, files, probs)
    assert set(changed) >= {"index.html", "script.js"}
    assert cp.static_web_checks(tmp_path, cp._files(tmp_path)) == []
    js = (tmp_path / "script.js").read_text()
    assert "'restart-btn'" in js and js.rstrip().endswith("startGame();")
    assert 'id="hint"' in (tmp_path / "index.html").read_text()


def test_undefined_call_check(tmp_path):
    files = _web(
        tmp_path,
        '<html><head><link rel="stylesheet" href="style.css"></head><body><script src="script.js"></script></body></html>',
        "function draw(ctx) { ctx.fill(); }\nconst go = (cb) => cb();\nconfetti({});\ndraw(null); go(draw);\n",
    )
    msgs = [p["message"] for p in cp.static_web_checks(tmp_path, files)]
    assert len(msgs) == 1 and "confetti()" in msgs[0]


def test_iife_call_insertion(tmp_path):
    files = _web(
        tmp_path,
        '<html><head><link rel="stylesheet" href="style.css"></head><body><script src="script.js"></script></body></html>',
        "(function() {\n    function initGame() {}\n})();\n",
    )
    probs = cp.static_web_checks(tmp_path, files)
    cp.auto_fix(tmp_path, files, probs)
    js = (tmp_path / "script.js").read_text()
    assert js.index("initGame();") < js.index("})();")


def test_enclosing_block():
    js = "function a(){\n  if(x){\n    y();\n  }\n}\nfunction b(){ return 2; }\n"
    assert cp.enclosing_block(js, 3, "js") == (0, 4)
    py = "import x\n\ndef f(a):\n    b = 1\n    return b\n\ndef g():\n    pass\n"
    assert cp.enclosing_block(py, 5, "py") == (2, 4)


def test_attribute_and_hints(tmp_path):
    (tmp_path / "main.py").write_text("x")
    tb = f'Traceback:\n  File "/usr/lib/x.py", line 3\n  File "{tmp_path}/main.py", line 7, in f\nNameError: name \'q\' is not defined'
    assert cp._attribute(tb, tmp_path, ["main.py"]) == ("main.py", 7)
    assert "getContext" in cp.hint_for("TypeError: canvas.fillRect is not a function")
    assert (
        cp.headline(
            "/x/script.js:1\n<!DOCTYPE>\n^\n\nSyntaxError: Unexpected token '<'\n    at wrap"
        )
        == "SyntaxError: Unexpected token '<'"
    )


def test_python_check_runs_and_attributes(tmp_path):
    (tmp_path / "util.py").write_text("def add(a, b):\n    return a + c\n")
    (tmp_path / "main.py").write_text(
        "from util import add\n\nif __name__ == '__main__':\n    print(add(1, 2))\n"
    )
    probs, notes = cp.check(tmp_path, "python", "python3 main.py")
    assert probs and probs[0]["file"] == "util.py" and probs[0]["line"] == 2
    (tmp_path / "util.py").write_text("def add(a, b):\n    return a + b\n")
    probs, notes = cp.check(tmp_path, "python", "python3 main.py")
    assert probs == [] and "ran main.py" in notes


def test_interactive_program_is_not_a_crash(tmp_path):
    (tmp_path / "main.py").write_text("name = input('name? ')\nprint(name)\n")
    assert cp.check(tmp_path, "python", "python3 main.py")[0] == []


class FakeLLM:
    """Plays a small model: plan JSON, then file bodies keyed by file name in the prompt."""

    def __init__(self, files: dict[str, str], plan: dict):
        self.files, self.plan, self.prompts = files, plan, []
        self.calls = self.tokens = 0

    def chat(
        self, system, user, *, schema=None, max_tokens=0, temperature=0, on_text=None
    ):
        self.calls += 1
        self.prompts.append(user)
        if schema:
            return json.dumps(self.plan), False
        target = user.rsplit("Write the complete `", 1)[-1].split("`", 1)[0]
        return "```\n" + self.files[target] + "\n```", False

    def json(self, system, user, schema, max_tokens=0):
        return json.loads(self.chat(system, user, schema=schema)[0])


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_run_end_to_end_and_follow_up_keeps_context(tmp_path, monkeypatch):
    folder = tmp_path / "calc"
    fake = FakeLLM(
        {
            "main.py": "import sys\n\nif __name__ == '__main__':\n    print(sum(map(float, sys.argv[1:])))\n"
        },
        {
            "summary": "Adds numbers from the command line",
            "stack": "python",
            "files": [{"path": "main.py", "action": "create", "purpose": "adds args"}],
            "run": "python3 main.py 1 2",
        },
    )
    monkeypatch.setattr(cp, "LLM", lambda: fake)
    monkeypatch.setattr(cp, "browser_check", lambda *a, **k: ([], "skipped"))
    job = {"task": "build an adder CLI", "started": 0, "steps": [], "files": []}
    summary = cp.run(job, folder)
    assert "Adds numbers" in summary and "Run it with" in summary
    state = cp.load_state(folder)
    assert state["stack"] == "python" and state["files"]["main.py"] == "adds args"
    assert state["history"][0]["result"] == "done, checks passed"
    log = subprocess.run(
        ["git", "log", "--oneline"], cwd=folder, capture_output=True, text=True
    ).stdout
    assert "ultron: build an adder CLI" in log
    assert ".ultron/" in (folder / ".gitignore").read_text()

    # Follow-up: the planner sees the earlier request, the files and their contents.
    fake.plan = {
        "summary": "Add --avg",
        "stack": "python",
        "files": [
            {"path": "main.py", "action": "modify", "purpose": "adds args, --avg"}
        ],
        "run": "",
    }
    fake.files["main.py"] = (
        "import sys\n\nif __name__ == '__main__':\n    nums = [float(x) for x in sys.argv[1:] if x != '--avg']\n"
        "    print(sum(nums) / len(nums) if '--avg' in sys.argv and nums else sum(nums))\n"
    )
    job2 = {"task": "add an --avg flag", "started": 0, "steps": [], "files": []}
    cp.run(job2, folder)
    plan_prompt = next(p for p in fake.prompts[2:] if "REQUEST: add an --avg flag" in p)
    assert "build an adder CLI" in plan_prompt and "--- main.py ---" in plan_prompt
    write_prompt = fake.prompts[-1]
    assert "CURRENT CONTENT OF main.py" in write_prompt
    assert len(cp.load_state(folder)["history"]) == 2
    out = subprocess.run(
        [sys.executable, "main.py", "2", "4", "--avg"],
        cwd=folder,
        capture_output=True,
        text=True,
    ).stdout
    assert out.strip() == "3.0"


def test_fix_loop_feeds_errors_back(tmp_path, monkeypatch):
    folder = tmp_path / "p"
    bodies = iter(
        [
            "def main():\n    print(undefined_name)\n\nif __name__ == '__main__':\n    main()\n",
            "def main():\n    print('ok')\n\nif __name__ == '__main__':\n    main()\n",
        ]
    )
    fake = FakeLLM(
        {},
        {
            "summary": "s",
            "stack": "python",
            "files": [{"path": "main.py", "action": "create", "purpose": "p"}],
            "run": "python3 main.py",
        },
    )
    fake.files = type("D", (dict,), {"__getitem__": lambda self, k: next(bodies)})()
    monkeypatch.setattr(cp, "LLM", lambda: fake)
    job = {"task": "print ok", "started": 0, "steps": [], "files": []}
    cp.run(job, folder)
    assert any("NameError" in p and "FIX THESE PROBLEMS" in p for p in fake.prompts)
    assert cp.load_state(folder)["history"][-1]["result"] == "done, checks passed"
    assert [s["kind"] for s in job["steps"]][-1] == "done"


@pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists(),
    reason="macOS sandbox",
)
def test_generated_code_is_sandboxed_without_full_access(tmp_path, monkeypatch):
    monkeypatch.delenv("ULTRON_CODE_FULL_ACCESS", raising=False)
    escape = Path.home() / ".forge-sandbox-escape-test"
    (tmp_path / "main.py").write_text(
        f"from pathlib import Path\nPath({str(escape)!r}).write_text('x')\n(Path(__file__).parent / 'ok.txt').write_text('y')\n"
    )
    try:
        code, out = cp.run_project([cp._py(), "main.py"], tmp_path, 20)
        assert not escape.exists() and "Operation not permitted" in out
        code, out = cp.run_project(
            [cp._py(), "-c", "open('inside.txt','w').write('z')"], tmp_path, 20
        )
        assert code == 0 and (tmp_path / "inside.txt").exists()
    finally:
        escape.unlink(missing_ok=True)


def test_full_access_runs_unsandboxed(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    code, out = cp.run_project(
        [cp._py(), "-c", "import os; print(os.environ.get('HOME'))"], tmp_path, 20
    )
    assert code == 0 and out.strip() == str(Path.home())
