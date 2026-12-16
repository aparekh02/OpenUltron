"""Ultron's file tools: open, list, read, write, edit, move, copy, delete (Trash)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ultron.server import file_tools as ft


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ft, "_HOME", tmp_path)
    dirs = {n.lower(): tmp_path / n for n in ("Desktop", "Documents", "Downloads")}
    for d in dirs.values():
        d.mkdir()
    monkeypatch.setattr(ft, "_HOME_DIRS", {**dirs, "home": tmp_path})
    monkeypatch.setattr(ft, "_PROTECTED", {Path("/"), tmp_path, *dirs.values()})
    monkeypatch.setattr(
        ft, "_trash", lambda p: (p.rename(tmp_path / f"trashed-{p.name}"), "trashed")[1]
    )
    monkeypatch.delenv("ULTRON_CODE_FULL_ACCESS", raising=False)
    ft._LAST.clear()
    return tmp_path


def test_resolve_forms(home):
    assert ft.resolve("Downloads") == home / "Downloads"
    assert ft.resolve("my desktop folder") == home / "Desktop"
    assert ft.resolve("Desktop/a.txt") == home / "Desktop" / "a.txt"
    assert ft.resolve("notes/x.md") == home / "notes" / "x.md"
    assert ft.resolve("/etc/hosts") == Path("/etc/hosts")
    assert ft.show(home / "Desktop" / "a.txt") == "~/Desktop/a.txt"


def test_write_read_append_edit(home):
    assert "Wrote" in ft.run(
        "write_file", {"path": "Desktop/n/a.txt", "content": "hi"}, ""
    )
    assert (home / "Desktop/n/a.txt").read_text() == "hi"
    ft.run(
        "write_file",
        {"path": "Desktop/n/a.txt", "content": " there", "mode": "append"},
        "",
    )
    assert ft.run("read_file", {"path": "Desktop/n/a.txt"}, "")["data"] == "hi there"
    held = ft.run("write_file", {"path": "Desktop/n/a.txt", "content": "new"}, "")
    assert held["action"] == "write_file"  # overwrite asks first
    held = ft.run(
        "edit_file", {"path": "Desktop/n/a.txt", "find": "there", "replace": "you"}, ""
    )
    assert "Changed 1" in ft.execute(held["action"], held["args"])
    assert (home / "Desktop/n/a.txt").read_text() == "hi you"


def test_list_then_number(home):
    (home / "Documents/b.txt").write_text("b")
    (home / "Documents/sub").mkdir()
    out = ft.run("list_folder", {"path": "documents"}, "")
    assert out["data"]["count"] == 2
    names = {r["name"] for r in out["data"]["items"]}
    assert names == {"b.txt", "sub/"}
    n = next(r["number"] for r in out["data"]["items"] if r["name"] == "b.txt")
    assert ft.run("file_info", {"path": str(n)}, "")["size"] == "1 B"


def test_move_copy_delete(home):
    (home / "Desktop/a.txt").write_text("a")
    assert "Copied" in ft.run(
        "copy_path", {"path": "Desktop/a.txt", "to": "Documents"}, ""
    )
    assert (home / "Documents/a.txt").exists()
    held = ft.run(
        "move_path", {"path": "Desktop/a.txt", "to": "Downloads/renamed.txt"}, ""
    )
    ft.execute(held["action"], held["args"])
    assert (home / "Downloads/renamed.txt").exists() and not (
        home / "Desktop/a.txt"
    ).exists()
    held = ft.run("delete_path", {"path": "Documents/a.txt"}, "")
    assert ft.execute(held["action"], held["args"]) == "trashed"
    assert not (home / "Documents/a.txt").exists()


def test_protected_and_existing(home):
    assert "won't delete" in ft.run("delete_path", {"path": "Desktop"}, "")
    assert "won't delete" in ft.run("delete_path", {"path": "/"}, "")
    assert "won't move" in ft.run("move_path", {"path": "~", "to": "Desktop"}, "")
    (home / "Desktop/a").write_text("1")
    (home / "Documents/a").write_text("2")
    assert "already exists" in ft.run(
        "copy_path", {"path": "Desktop/a", "to": "Documents"}, ""
    )


def test_full_access_runs_now(home, monkeypatch):
    monkeypatch.setenv("ULTRON_CODE_FULL_ACCESS", "1")
    (home / "Desktop/a.txt").write_text("a")
    assert ft.run("delete_path", {"path": "Desktop/a.txt"}, "") == "trashed"
    (home / ".env").write_text("K=1")
    assert ft.run("read_file", {"path": "~/.env"}, "")["data"] == "K=1"
    assert "won't delete" in ft.run("delete_path", {"path": "Downloads"}, "")


def test_secrets_not_read_by_default(home):
    (home / ".env").write_text("K=1")
    assert "secrets" in ft.run("read_file", {"path": "~/.env"}, "")


def test_instant_open(home):
    (home / "Desktop/notes.txt").write_text("x")
    d = str(home / "Desktop")
    assert ft.instant("open my downloads folder") == (
        "open_path",
        {"path": str(home / "Downloads")},
    )
    assert ft.instant("open notes.txt on my desktop") == (
        "open_path",
        {"path": d + "/notes.txt"},
    )
    assert ft.instant(f"open {d}") == ("open_path", {"path": d})
    assert ft.instant("open safari") is None
    assert ft.instant("open missing.txt") is None


def test_rename_in_place(home):
    (home / "Desktop/t").mkdir()
    (home / "Desktop/t/a.txt").write_text("a")
    held = ft.run("move_path", {"path": "Desktop/t/a.txt", "to": "b.txt"}, "")
    assert held["args"]["to"] == str(home / "Desktop/t/b.txt")
    held = ft.run("move_path", {"path": "Desktop/t/a.txt", "to": "Documents"}, "")
    assert held["args"]["to"] == str(home / "Documents/a.txt")


def test_instant_ops(home):
    (home / "Desktop/notes.txt").write_text("x")
    n = str(home / "Desktop/notes.txt")
    assert ft.instant("copy ~/Desktop/notes.txt to my documents") == (
        "copy_path",
        {"path": n, "to": "documents"},
    )
    assert ft.instant("copy notes.txt on my desktop to documents") == (
        "copy_path",
        {"path": n, "to": "documents"},
    )
    assert ft.instant("move ~/Desktop/notes.txt to downloads") == (
        "move_path",
        {"path": n, "to": "downloads"},
    )
    assert ft.instant("rename ~/Desktop/notes.txt to todo.txt") == (
        "move_path",
        {"path": n, "to": "todo.txt"},
    )
    assert ft.instant("delete ~/Desktop/notes.txt") == ("delete_path", {"path": n})
    assert ft.instant("delete the ads") is None  # not a path: the model decides
    assert ft.instant("make a folder called ~/Desktop/new") == (
        "make_folder",
        {"path": str(home / "Desktop/new")},
    )
    assert ft.instant("create a folder called stuff") is None
    assert ft.instant("show ~/Desktop/notes.txt in finder") == (
        "reveal_in_finder",
        {"path": n},
    )
