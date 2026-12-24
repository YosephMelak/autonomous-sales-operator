"""Durable record of the session, every contract call and its first answer."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class ContractStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT UNIQUE NOT NULL,
                    input_json TEXT NOT NULL, stopped INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS calls (
                    scope TEXT NOT NULL, tool TEXT NOT NULL, key TEXT NOT NULL,
                    answer_json TEXT, started_at REAL NOT NULL,
                    PRIMARY KEY (scope, tool, key)
                );
                """
            )

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10.0)
        db.row_factory = sqlite3.Row
        return db

    # --- Calls: the first answer is the only answer ---
    def forget_unfinished(self) -> None:
        """At startup: calls that a dead process never answered may be done again."""
        with self._db() as db:
            db.execute("DELETE FROM calls WHERE answer_json IS NULL")

    def claim(self, scope: str, tool: str, key: str) -> bool:
        """True for exactly one caller, who must then finish or drop the call."""
        with self._db() as db:
            return db.execute(
                "INSERT OR IGNORE INTO calls (scope, tool, key, started_at) VALUES (?, ?, ?, ?)",
                (scope, tool, key, time.time()),
            ).rowcount == 1

    def finish(self, scope: str, tool: str, key: str, answer: dict[str, Any]) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE calls SET answer_json = ? WHERE scope = ? AND tool = ? AND key = ?",
                (json.dumps(answer), scope, tool, key),
            )

    def drop(self, scope: str, tool: str, key: str) -> None:
        with self._db() as db:
            db.execute(
                "DELETE FROM calls WHERE scope = ? AND tool = ? AND key = ? AND answer_json IS NULL", (scope, tool, key)
            )

    def lookup(self, scope: str, tool: str, key: str) -> tuple[bool, dict[str, Any] | None]:
        """(is the call known, its answer if finished)"""
        with self._db() as db:
            row = db.execute(
                "SELECT answer_json FROM calls WHERE scope = ? AND tool = ? AND key = ?", (scope, tool, key)
            ).fetchone()
        return (False, None) if row is None else (True, json.loads(row["answer_json"]) if row["answer_json"] else None)

    def unfinished(self, scope: str, tool: str) -> list[str]:
        with self._db() as db:
            return [r["key"] for r in db.execute(
                "SELECT key FROM calls WHERE scope = ? AND tool = ? AND answer_json IS NULL ORDER BY started_at", (scope, tool)
            )]

    # --- Sessions ---
    def open_session(self, run_id: str, session: dict[str, Any]) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO sessions (run_id, input_json) VALUES (?, ?)", (run_id, json.dumps(session)))

    def current_session(self) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM sessions ORDER BY seq DESC LIMIT 1").fetchone()
        return None if row is None else {
            "run_id": row["run_id"], "stopped": bool(row["stopped"]), "input": json.loads(row["input_json"])
        }

    def mark_stopped(self, run_id: str) -> None:
        with self._db() as db:
            db.execute("UPDATE sessions SET stopped = 1 WHERE run_id = ?", (run_id,))
