"""Persistent memory for Ultron's coding agent (SQLite + FTS5).

Notes live in scopes: "global" (things true everywhere: the user's
preferences, machine facts, conventions) and one scope per project folder
(architecture, decisions, how to run/test, gotchas). The agent writes them
with the `remember` tool and searches them with `recall`; each job's summary
is stored automatically, and the most relevant notes are put into the next
job's prompt, so a small model doesn't have to rediscover a project.

Stored in ~/.openjarvis/agent/memory.db (override: ULTRON_AGENT_MEMORY).
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from ultron.core.paths import get_config_dir

_LOCK = threading.Lock()
GLOBAL = "global"


def _db_path() -> Path:
    p = os.environ.get("ULTRON_AGENT_MEMORY")
    return Path(p) if p else get_config_dir() / "agent" / "memory.db"


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY,
            scope TEXT NOT NULL,
            key TEXT,
            text TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'note',
            created REAL NOT NULL,
            updated REAL NOT NULL,
            UNIQUE(scope, key)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
            text, key, scope UNINDEXED, content='notes', content_rowid='id'
        );
        CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
            INSERT INTO notes_fts(rowid, text, key, scope) VALUES (new.id, new.text, new.key, new.scope);
        END;
        CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
            INSERT INTO notes_fts(notes_fts, rowid, text, key, scope) VALUES ('delete', old.id, old.text, old.key, old.scope);
        END;
        CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
            INSERT INTO notes_fts(notes_fts, rowid, text, key, scope) VALUES ('delete', old.id, old.text, old.key, old.scope);
            INSERT INTO notes_fts(rowid, text, key, scope) VALUES (new.id, new.text, new.key, new.scope);
        END;
        """
    )
    return c


def scope_for(folder: Path | str | None) -> str:
    return str(Path(folder).resolve()) if folder else GLOBAL


def remember(scope: str, text: str, key: str | None = None, kind: str = "note") -> int:
    """Add a note, or replace the note with the same key in that scope."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty note")
    key = (key or "").strip() or None
    now = time.time()
    with _LOCK, _conn() as c:
        if key:
            row = c.execute(
                "SELECT id FROM notes WHERE scope=? AND key=?", (scope, key)
            ).fetchone()
            if row:
                c.execute(
                    "UPDATE notes SET text=?, kind=?, updated=? WHERE id=?",
                    (text, kind, now, row["id"]),
                )
                return int(row["id"])
        cur = c.execute(
            "INSERT INTO notes(scope, key, text, kind, created, updated) VALUES (?,?,?,?,?,?)",
            (scope, key, text, kind, now, now),
        )
        return int(cur.lastrowid)


def _fts_query(q: str) -> str:
    words = [w for w in re.findall(r"[\w.-]+", q.lower()) if len(w) > 1][:12]
    return " OR ".join(f'"{w}"' for w in words)


def recall(
    query: str = "", scopes: list[str] | None = None, limit: int = 8
) -> list[dict[str, Any]]:
    """Best-matching notes (FTS5 bm25) in the given scopes; newest first when no query."""
    scopes = scopes or [GLOBAL]
    marks = ",".join("?" * len(scopes))
    with _LOCK, _conn() as c:
        fq = _fts_query(query)
        if fq:
            rows = c.execute(
                f"SELECT n.* FROM notes_fts f JOIN notes n ON n.id = f.rowid "
                f"WHERE notes_fts MATCH ? AND n.scope IN ({marks}) ORDER BY bm25(notes_fts) LIMIT ?",
                (fq, *scopes, limit),
            ).fetchall()
        else:
            rows = []
        if len(rows) < limit:  # top up with the most recent notes
            seen = {r["id"] for r in rows}
            more = c.execute(
                f"SELECT * FROM notes WHERE scope IN ({marks}) ORDER BY updated DESC LIMIT ?",
                (*scopes, limit * 2),
            ).fetchall()
            rows += [r for r in more if r["id"] not in seen][: limit - len(rows)]
    return [dict(r) for r in rows]


def forget(note_id: int) -> bool:
    with _LOCK, _conn() as c:
        return c.execute("DELETE FROM notes WHERE id=?", (int(note_id),)).rowcount > 0


def brief(folder: Path | str | None, query: str = "", limit: int = 10) -> str:
    """A compact memory block for the agent's prompt."""
    notes = recall(query, [scope_for(folder), GLOBAL], limit)
    if not notes:
        return ""
    lines = []
    for n in notes:
        tag = (
            "global"
            if n["scope"] == GLOBAL
            else ("last job" if n["kind"] == "job" else "project")
        )
        key = f"{n['key']}: " if n["key"] else ""
        lines.append(f"- [#{n['id']} {tag}] {key}{n['text'][:400]}")
    return "\n".join(lines)
