"""SQLite persistence: the room's messages, tasks, approval prompts, audit log."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    id TEXT PRIMARY KEY, prompt TEXT NOT NULL, status TEXT NOT NULL,
    lead TEXT, result TEXT, error TEXT, created REAL, updated REAL, meta TEXT);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, ts REAL,
    sender TEXT NOT NULL, recipient TEXT, kind TEXT NOT NULL, text TEXT, meta TEXT);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id);
CREATE TABLE IF NOT EXISTS prompts(
    id TEXT PRIMARY KEY, task_id TEXT, agent TEXT, kind TEXT, title TEXT,
    detail TEXT, status TEXT, answer TEXT, created REAL, resolved REAL);
CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, task_id TEXT, agent TEXT,
    tool TEXT, input TEXT, decision TEXT, outcome TEXT);
"""

ACTIVE = ("queued", "planning", "running", "reviewing")
FINAL = ("done", "failed", "cancelled", "interrupted")


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
            self._db.commit()

    # ------------------------------------------------------------ helpers
    def _exec(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [self._row(r) for r in self._db.execute(sql, args).fetchall()]

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        out = dict(row)
        if "meta" in out:
            out["meta"] = json.loads(out["meta"]) if out["meta"] else {}
        return out

    # -------------------------------------------------------------- tasks
    def create_task(self, prompt: str, meta: dict | None = None) -> dict:
        task_id = "t" + uuid.uuid4().hex[:8]
        now = time.time()
        self._exec("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)",
                   (task_id, prompt, "queued", None, None, None, now, now,
                    json.dumps(meta or {})))
        return self.get_task(task_id)

    def update_task(self, task_id: str, **fields: Any) -> dict:
        if "meta" in fields:
            fields["meta"] = json.dumps(fields["meta"])
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE tasks SET {cols} WHERE id=?",
                   (*fields.values(), task_id))
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM tasks WHERE id=?", (task_id,))
        return rows[0] if rows else None

    def list_tasks(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM tasks ORDER BY created DESC LIMIT ?",
                          (limit,))

    def interrupt_stale(self) -> int:
        """After a restart nothing is running: close out what was in flight."""
        marks = ",".join("?" * len(ACTIVE))
        cur = self._exec(
            f"UPDATE tasks SET status='interrupted', updated=?, "
            f"error='The hub restarted while this was running.' "
            f"WHERE status IN ({marks})", (time.time(), *ACTIVE))
        self._exec("UPDATE prompts SET status='expired', resolved=? "
                   "WHERE status='pending'", (time.time(),))
        return cur.rowcount

    # ----------------------------------------------------------- messages
    def add_message(self, *, sender: str, kind: str, text: str,
                    task_id: str | None = None, recipient: str | None = None,
                    meta: dict | None = None) -> dict:
        now = time.time()
        cur = self._exec(
            "INSERT INTO messages(task_id, ts, sender, recipient, kind, text, meta)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, now, sender, recipient, kind, text, json.dumps(meta or {})))
        return {"id": cur.lastrowid, "task_id": task_id, "ts": now,
                "sender": sender, "recipient": recipient, "kind": kind,
                "text": text, "meta": meta or {}}

    def messages(self, after: int = 0, task_id: str | None = None,
                 limit: int = 500) -> list[dict]:
        if task_id:
            return self._rows(
                "SELECT * FROM messages WHERE id>? AND task_id=? ORDER BY id LIMIT ?",
                (after, task_id, limit))
        return self._rows(
            "SELECT * FROM messages WHERE id>? ORDER BY id LIMIT ?", (after, limit))

    def recent_messages(self, limit: int, kinds: tuple[str, ...]) -> list[dict]:
        marks = ",".join("?" * len(kinds))
        rows = self._rows(
            f"SELECT * FROM messages WHERE kind IN ({marks}) "
            f"ORDER BY id DESC LIMIT ?", (*kinds, limit))
        return list(reversed(rows))

    # ------------------------------------------------------------ prompts
    def create_prompt(self, *, task_id: str | None, agent: str, kind: str,
                      title: str, detail: str) -> dict:
        prompt_id = "p" + uuid.uuid4().hex[:8]
        self._exec("INSERT INTO prompts VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (prompt_id, task_id, agent, kind, title, detail, "pending",
                    None, time.time(), None))
        return self.get_prompt(prompt_id)

    def resolve_prompt(self, prompt_id: str, status: str, answer: str = "") -> dict | None:
        self._exec("UPDATE prompts SET status=?, answer=?, resolved=? "
                   "WHERE id=? AND status='pending'",
                   (status, answer, time.time(), prompt_id))
        return self.get_prompt(prompt_id)

    def get_prompt(self, prompt_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM prompts WHERE id=?", (prompt_id,))
        return rows[0] if rows else None

    def pending_prompts(self) -> list[dict]:
        return self._rows("SELECT * FROM prompts WHERE status='pending' "
                          "ORDER BY created")

    # -------------------------------------------------------------- audit
    def audit(self, *, task_id: str | None, agent: str, tool: str, input: str,
              decision: str, outcome: str = "") -> None:
        self._exec("INSERT INTO audit(ts, task_id, agent, tool, input, decision,"
                   " outcome) VALUES(?,?,?,?,?,?,?)",
                   (time.time(), task_id, agent, tool, input[:4000], decision,
                    outcome[:2000]))

    def audit_log(self, limit: int = 200) -> list[dict]:
        return self._rows("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    def close(self) -> None:
        with self._lock:
            self._db.close()
