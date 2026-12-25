"""Everything the market agent must remember for one run. Survives a restart."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


PINNED = {"we promised", "they told us", "decision"}  # shown on their own, never trimmed with the history


def newest(rows: list[dict[str, str]], limit: int, chars: int) -> list[dict[str, str]]:
    """The last rows that fit, in order. Old rows fall off first; they stay in the database."""
    kept: list[dict[str, str]] = []
    for row in reversed(rows[-limit:]):
        chars -= len(json.dumps(row, ensure_ascii=False)) + 2
        if chars < 0 and kept:
            break
        kept.append(row)
    return kept[::-1]


class AgentState:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS facts (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, person TEXT NOT NULL, at TEXT NOT NULL,
                    kind TEXT NOT NULL, text TEXT NOT NULL, UNIQUE (person, at, kind, text)
                );
                CREATE TABLE IF NOT EXISTS ledger (
                    key TEXT PRIMARY KEY, event TEXT NOT NULL, tool TEXT NOT NULL, kind TEXT NOT NULL,
                    person TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL DEFAULT '',
                    at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, body TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'waiting', tries INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10.0)
        db.row_factory = sqlite3.Row
        return db

    # --- Facts: one current value per name ---
    def get(self, name: str, default: Any = None) -> Any:
        with self._db() as db:
            row = db.execute("SELECT value FROM facts WHERE name = ?", (name,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put(self, name: str, value: Any) -> None:
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO facts (name, value) VALUES (?, ?)", (name, json.dumps(value)))

    def add(self, name: str, items: list[Any]) -> None:
        """Add to a list fact without repeats, in one transaction."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM facts WHERE name = ?", (name,)).fetchone()
            value = json.loads(row["value"]) if row else []
            value += [i for i in items if i not in value]
            db.execute("INSERT OR REPLACE INTO facts (name, value) VALUES (?, ?)", (name, json.dumps(value)))

    # --- History per person ---
    def log(self, person: str, at: str, kind: str, text: str) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO history (person, at, kind, text) VALUES (?, ?, ?, ?)", (person, at, kind, text[:1500]))

    def history(self, person: str) -> list[dict[str, str]]:
        with self._db() as db:
            return [dict(r) for r in db.execute("SELECT at, kind, text FROM history WHERE person = ? ORDER BY seq", (person,))]

    def talk(self, person: str, limit: int, chars: int) -> list[dict[str, str]]:
        return newest([h for h in self.history(person) if h["kind"] not in PINNED], limit, chars)

    def pinned(self, person: str, chars: int = 8000) -> list[dict[str, str]]:
        """Promises, stated facts and decisions, each once and word for word."""
        seen: dict[tuple[str, str], dict[str, str]] = {}
        for h in self.history(person):
            if h["kind"] in PINNED:
                seen.pop((h["kind"], h["text"]), None)
                seen[(h["kind"], h["text"])] = h
        return newest(list(seen.values()), len(seen), chars) if seen else []

    def people(self) -> list[str]:
        with self._db() as db:
            return [r["person"] for r in db.execute("SELECT person FROM history GROUP BY person ORDER BY MIN(seq)")]

    # --- Ledger: every write to the world ---
    def begin(self, key: str, **row: str) -> bool:
        with self._db() as db:
            return db.execute(
                "INSERT OR IGNORE INTO ledger (key, event, tool, kind, person, args, status, at) "
                "VALUES (:key, :event, :tool, :kind, :person, :args, 'started', :at)", {"key": key, **row},
            ).rowcount == 1

    def settle(self, key: str, status: str, result: str) -> None:
        with self._db() as db:
            if status == "failed":  # certainly not done, so it may be tried again
                db.execute("DELETE FROM ledger WHERE key = ?", (key,))
            else:
                db.execute("UPDATE ledger SET status = ?, result = ? WHERE key = ?", (status, result[:2000], key))

    def ledger(self, **where: str) -> list[dict[str, str]]:
        clause = " AND ".join(f"{k} = :{k}" for k in where) or "1=1"
        with self._db() as db:
            return [dict(r) for r in db.execute(f"SELECT * FROM ledger WHERE {clause} ORDER BY rowid", where)]

    # --- Events: written down before any work ---
    def enqueue(self, event: dict[str, Any]) -> None:
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO events (event_id, body) VALUES (?, ?)", (event["event_id"], json.dumps(event)))

    def next_event(self) -> dict[str, Any] | None:
        with self._db() as db:
            # A heartbeat plans for everyone and is slow, so it goes last. A refusal can wait for a customer who wrote; a yes cannot.
            row = db.execute("SELECT * FROM events WHERE status = 'waiting' ORDER BY tries, CASE WHEN json_extract(body, '$.kind') = 'tick' THEN 2 "
                "WHEN json_extract(body, '$.kind') = 'approval.decided' AND (json_extract(body, '$.payload.approved') = 0 OR json_extract(body, '$.payload.decision') = 'rejected') THEN 1 ELSE 0 END, seq LIMIT 1").fetchone()
        return None if row is None else {"event": json.loads(row["body"]), "tries": row["tries"]}

    def close_event(self, event_id: str, status: str, summary: str) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE events SET status = ?, summary = ?, tries = tries + 1 WHERE event_id = ?", (status, summary, event_id)
            )

    def parked(self, max_tries: int) -> list[str]:
        """Work that failed three times. Old heartbeats are left out, because the next one does the same."""
        with self._db() as db:
            rows = db.execute("SELECT event_id, body FROM events WHERE status = 'deferred' AND tries < ? ORDER BY seq", (max_tries,)).fetchall()
        return [r["event_id"] for r in rows if json.loads(r["body"])["kind"] != "tick"]

    def reopen(self, event_ids: list[str]) -> None:
        with self._db() as db:
            db.executemany("UPDATE events SET status = 'waiting' WHERE event_id = ? AND status = 'deferred'", [(i,) for i in event_ids])

    def event_state(self, event_id: str) -> tuple[str, str]:
        with self._db() as db:
            row = db.execute("SELECT status, summary FROM events WHERE event_id = ?", (event_id,)).fetchone()
        return (row["status"], row["summary"]) if row else ("unknown", "")
