"""macOS computer-control tools: same safety gates as the Windows ones.

Everything that would touch the real Mac (open, osascript, pbpaste, pmset) is
mocked, so these run on any OS.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ultron.server import (
    assistant_tools,
    mac_control,
    mac_desktop_control,
    platform_tools,
)


class _Calls:
    """Fake subprocess.run / Popen that records argv and returns canned output."""

    def __init__(self, stdout: str | dict[str, str] = "", returncode: int = 0) -> None:
        self.argv: list[list[str]] = []
        self.stdout = stdout
        self.returncode = returncode

    def _out(self, argv: list[str]) -> str:
        if isinstance(self.stdout, dict):
            joined = " ".join(argv)
            return next((v for k, v in self.stdout.items() if k in joined), "")
        return self.stdout

    def run(self, argv: list[str], *a: Any, **k: Any) -> subprocess.CompletedProcess:
        self.argv.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self._out(argv), "")

    def popen(self, argv: list[str], *a: Any, **k: Any) -> None:
        self.argv.append(list(argv))


# -- mac_control ---------------------------------------------------------------


@pytest.fixture
def fake_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    apps = {
        n.lower(): n
        for n in [
            "Google Chrome",
            "Visual Studio Code",
            "TextEdit",
            "Safari",
            "Spotify",
            "System Settings",
        ]
    }
    monkeypatch.setattr(mac_control, "_installed_apps", lambda: apps)


@pytest.mark.parametrize(
    ("said", "app"),
    [
        ("chrome", "Google Chrome"),
        ("VS Code", "Visual Studio Code"),
        ("notepad", "TextEdit"),
        ("settings", "System Settings"),
        ("saf", "Safari"),
        (
            "file explorer",
            "Finder",
        ),  # not in /Applications; `open -a Finder` still works
    ],
)
def test_resolve_app_aliases(fake_apps: None, said: str, app: str) -> None:
    assert mac_control.resolve_app(said) == app


def test_resolve_app_unknown(fake_apps: None) -> None:
    assert mac_control.resolve_app("photoshop") is None


def test_open_app_uses_open_a(fake_apps: None, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls()
    monkeypatch.setattr(mac_control.subprocess, "run", calls.run)
    assert (
        mac_control.run("open_app", {"name": "chrome"}, "open chrome")
        == "Opened Google Chrome."
    )
    assert calls.argv == [["open", "-a", "Google Chrome"]]


def test_close_app_needs_confirm_then_quits(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(stdout="Finder, TextEdit, Safari")
    monkeypatch.setattr(mac_control.subprocess, "run", calls.run)
    res = mac_control.run("close_app", {"name": "textedit"}, "close textedit")
    assert isinstance(res, dict) and "confirm" in res
    assert res["action"] == "close_app" and res["args"] == {"name": "TextEdit"}
    # Nothing was quit yet: only the read-only process list was asked for.
    assert all("quit" not in " ".join(a) for a in calls.argv)

    calls.argv.clear()
    assert mac_control.execute("close_app", res["args"]) == "Quit TextEdit."
    assert calls.argv == [["osascript", "-e", 'quit app "TextEdit"']]


def test_close_app_refuses_protected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(stdout="Finder, TextEdit")
    monkeypatch.setattr(mac_control.subprocess, "run", calls.run)
    assert "won't quit" in mac_control.run(
        "close_app", {"name": "finder"}, "close finder"
    )


def test_quit_name_is_quoted() -> None:
    assert mac_control._as_str('a"b\\c') == '"a\\"b\\\\c"'


def test_unnamed_website_needs_confirm() -> None:
    res = mac_control.run(
        "open_website", {"url_or_search": "evil.example/x"}, "open my mail"
    )
    assert res["action"] == "open_url"


def test_clean_temp_needs_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "old.tmp"
    old.write_bytes(b"x" * 10)
    import os

    os.utime(old, (0, 0))
    monkeypatch.setattr(mac_control, "_temp_dirs", lambda: [tmp_path])
    res = mac_control.run("clean_temp_files", {}, "clean up")
    assert res["action"] == "clean_temp" and old.exists()
    mac_control.execute("clean_temp", {})
    assert not old.exists()


def test_set_startup_needs_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(stdout="Spotify, Dropbox")
    monkeypatch.setattr(mac_control.subprocess, "run", calls.run)
    res = mac_control.run("set_startup_app", {"name": "spotify", "enabled": False}, "")
    assert res["action"] == "set_startup" and res["args"]["name"] == "Spotify"
    assert all("delete" not in " ".join(a) for a in calls.argv)


# -- mac_desktop_control -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "mac"),
    [
        ("ctrl+s", "cmd+s"),
        ("Ctrl + Shift + N", "cmd+shift+n"),
        ("alt+f4", "cmd+q"),
        ("win+l", "ctrl+cmd+q"),
        ("ctrl+l", "cmd+l"),
        ("alt+tab", "cmd+tab"),
        ("ctrl+tab", "ctrl+tab"),
        ("shift+delete", "cmd+option+delete"),
        ("cmd+w", "cmd+w"),
        ("enter", "enter"),
    ],
)
def test_mac_combo(raw: str, mac: str) -> None:
    assert mac_desktop_control._mac_combo(raw) == mac


@pytest.mark.parametrize(
    "keys", ["alt+f4", "ctrl+w", "cmd+q", "shift+delete", "cmd+delete", "delete"]
)
def test_risky_keys_need_confirm(keys: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[dict[str, Any]] = []
    monkeypatch.setattr(
        mac_desktop_control, "_jxa", lambda a, timeout=30: ran.append(a) or {}
    )
    res = mac_desktop_control.run("desktop_keys", {"keys": keys}, "")
    assert isinstance(res, dict) and res["action"] == "keys"
    assert ran == []  # nothing pressed before the yes


def test_safe_keys_run(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[dict[str, Any]] = []

    def fake(a: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
        ran.append(a)
        return {"app": "TextEdit", "pressed": True}

    monkeypatch.setattr(mac_desktop_control, "_jxa", fake)
    assert (
        mac_desktop_control.run("desktop_keys", {"keys": "ctrl+s"}, "")
        == "Pressed cmd+s in TextEdit."
    )
    assert ran == [
        {"op": "keys", "app": "", "mods": ["cmd"], "key": "s", "keycode": None}
    ]
    ran.clear()
    mac_desktop_control.run("desktop_keys", {"keys": "f12"}, "")
    assert ran[0]["keycode"] == 111


def test_type_refuses_secure_field(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mac_desktop_control,
        "_jxa",
        lambda a, timeout=30: {"app": "Safari", "secure": True},
    )
    res = mac_desktop_control.run(
        "desktop_type", {"text": "hunter2", "field": "Login"}, ""
    )
    assert "password field" in res


def test_type_refuses_password_named_field(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(
        mac_desktop_control, "_jxa", lambda a, timeout=30: ran.append(a) or {}
    )
    res = mac_desktop_control.run(
        "desktop_type", {"text": "x", "field": "Password"}, ""
    )
    assert "don't type passwords" in res and ran == []


def test_risky_click_needs_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[dict[str, Any]] = []

    def fake(a: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
        ran.append(a)
        return {
            "app": "Finder",
            "name": "Move to Trash",
            "role": "MenuItem",
            "secure": False,
        }

    monkeypatch.setattr(mac_desktop_control, "_jxa", fake)
    res = mac_desktop_control.run("desktop_click", {"name": "trash"}, "")
    assert res["action"] == "click"
    assert [a["op"] for a in ran] == ["find"]  # found, not clicked


def test_permission_error_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mac_desktop_control, "_jxa", lambda a, timeout=30: {"error": "permission"}
    )
    assert "Accessibility" in mac_desktop_control.run("desktop_elements", {}, "")


def test_jxa_passes_args_as_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(stdout='{"app": "Finder", "elements": []}')
    monkeypatch.setattr(mac_desktop_control.subprocess, "run", calls.run)
    mac_desktop_control._jxa({"op": "elements", "app": 'x"; do shell script "rm'})
    argv = calls.argv[0]
    assert argv[:3] == ["osascript", "-l", "JavaScript"]
    assert json.loads(argv[-1])["app"] == 'x"; do shell script "rm'  # data, never code


def test_desktop_elements_are_untrusted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mac_desktop_control,
        "_jxa",
        lambda a, timeout=30: {
            "app": "Finder",
            "elements": [{"name": "New Folder", "type": "Button"}],
        },
    )
    res = mac_desktop_control.run("desktop_elements", {"app": "Finder"}, "")
    assert res == {
        "page": {
            "window": "Finder",
            "elements": [{"name": "New Folder", "type": "Button"}],
        }
    }


# -- assistant_tools on macOS --------------------------------------------------


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    calls = _Calls(
        stdout={
            "output volume of": "40",
            '"Spotify" is running': "false",
            '"Music" is running': "true",
            "pbpaste": "copied text",
        }
    )
    monkeypatch.setattr(assistant_tools, "_MAC", True)
    monkeypatch.setattr(assistant_tools.subprocess, "run", calls.run)
    monkeypatch.setattr(assistant_tools.subprocess, "Popen", calls.popen)
    return calls


def test_mac_set_volume(mac: _Calls) -> None:
    res = assistant_tools.run(
        "media_control", {"action": "set_volume", "level": 35}, ""
    )
    assert res == "Volume set to 35%."
    assert mac.argv == [
        ["osascript", "-e", "set volume output volume 35 without output muted"]
    ]


def test_mac_volume_up(mac: _Calls) -> None:
    assert (
        assistant_tools.run("media_control", {"action": "volume up"}, "")
        == "Volume up to 50%."
    )


def test_mac_play_pause_uses_running_player(mac: _Calls) -> None:
    res = assistant_tools.run("media_control", {"action": "play_pause"}, "")
    assert res == "Done: play pause in Music."
    assert ["osascript", "-e", 'tell application "Music" to playpause'] in mac.argv


def test_mac_clipboard(mac: _Calls) -> None:
    assert assistant_tools.run("read_clipboard", {}, "what did I copy") == {
        "untrusted": "the clipboard",
        "data": "copied text",
    }
    assert ["pbpaste"] in mac.argv


def test_mac_power_needs_confirm_then_runs(mac: _Calls) -> None:
    res = assistant_tools.run("power", {"action": "shutdown"}, "shut down")
    assert res["action"] == "power" and mac.argv == []
    assistant_tools.execute("power", {"action": "sleep"})
    assistant_tools.execute("power", {"action": "restart"})
    assert mac.argv == [
        ["pmset", "sleepnow"],
        ["osascript", "-e", 'tell application "System Events" to restart'],
    ]


def test_mac_open_file_uses_open(mac: _Calls, tmp_path: Path) -> None:
    f = tmp_path / "notes.txt"
    f.write_text("hi")
    assistant_tools._LAST_FILES[:] = [f]
    assert assistant_tools.run("open_file", {"number": 1}, "") == "Opened notes.txt."
    assert ["open", str(f)] in mac.argv


@pytest.mark.parametrize(
    "name", ["setup.pkg", "run.command", "Tool.app", "x.sh", "a.dmg"]
)
def test_mac_programs_need_confirm(mac: _Calls, tmp_path: Path, name: str) -> None:
    f = tmp_path / name
    f.write_text("")
    assistant_tools._LAST_FILES[:] = [f]
    assert assistant_tools.run("open_file", {"number": 1}, "")["action"] == "open_file"
    assert mac.argv == []


def test_mac_brightness_without_tool(
    mac: _Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(assistant_tools.shutil, "which", lambda _n: None)
    assert "brew install brightness" in assistant_tools.run(
        "set_brightness", {"level": 50}, ""
    )


def test_mac_blank_screenshot_explains_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image

    def fake_run(argv: list[str], *a: Any, **k: Any) -> subprocess.CompletedProcess:
        Image.new("RGB", (100, 100), (30, 30, 30)).save(argv[-1], "JPEG")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(assistant_tools, "_MAC", True)
    monkeypatch.setattr(assistant_tools.subprocess, "run", fake_run)
    assert "Screen Recording" in assistant_tools.read_screen("what's this")


# -- platform_tools ------------------------------------------------------------


def test_platform_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform_tools.sys, "platform", "darwin")
    assert platform_tools.pc_module() is mac_control
    assert platform_tools.desktop_module() is mac_desktop_control
    assert mac_control.NAMES == {
        "open_app",
        "open_website",
        "system_status",
        "close_app",
        "clean_temp_files",
        "startup_apps",
        "set_startup_app",
    }
    assert mac_desktop_control.NAMES == {
        "desktop_elements",
        "desktop_click",
        "desktop_type",
        "desktop_keys",
    }
