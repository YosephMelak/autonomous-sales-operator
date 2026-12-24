"""Durable SQLite persistence: checkpoints, idempotency, job locks, queues, approvals, and kill switch."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


# Locks and claimed jobs belong to a process that can die. Leases use the real clock, because
# simulated time says nothing about whether a process is alive. Longer than any one model turn.
LEASE_SECONDS = 180.0


class OperatorStore:
    """SQLite WAL-backed durable store for checkpoints and exactly-once execution."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    thread_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    last_step_id TEXT NOT NULL,
                    in_flight_op_id TEXT,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS idempotency_records (
                    op_type TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (op_type, idempotency_key)
                );

                CREATE TABLE IF NOT EXISTS job_locks (
                    lock_key TEXT PRIMARY KEY,
                    owner_run_id TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    lease_expires REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS work_queue (
                    job_id TEXT PRIMARY KEY,
                    queue_name TEXT NOT NULL,
                    dedup_key TEXT,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    dead_letter_reason TEXT,
                    lease_expires REAL NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_dedup
                    ON work_queue (queue_name, dedup_key)
                    WHERE dedup_key IS NOT NULL;

                CREATE TABLE IF NOT EXISTS kill_switch (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    engaged INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT 'system',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_spend (
                    sim_day TEXT PRIMARY KEY,
                    total_usd REAL NOT NULL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS approvals_queue (
                    approval_id TEXT PRIMARY KEY,
                    deal_id TEXT NOT NULL,
                    prospect_id TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    owner_note TEXT,
                    created_at TEXT NOT NULL,
                    decided_at TEXT
                );

                CREATE TABLE IF NOT EXISTS pilot_orders (
                    order_id TEXT PRIMARY KEY,
                    deal_id TEXT NOT NULL UNIQUE,
                    prospect_id TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    channel_type TEXT NOT NULL,
                    state TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    release TEXT,
                    customer_notified_stage TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_sandbox (
                    message_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    direction TEXT NOT NULL,
                    prospect_id TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    product_version TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    body TEXT NOT NULL,
                    quoted_price_usd REAL,
                    evidence_claim_ids_json TEXT NOT NULL,
                    virtual_now TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calendar_calls (
                    call_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    prospect_id TEXT NOT NULL,
                    person_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    scheduled_for TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            for table in ("job_locks", "work_queue"):  # databases created before leases existed
                columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                if "lease_expires" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN lease_expires REAL NOT NULL DEFAULT 0")
            conn.execute(
                """
                INSERT OR IGNORE INTO kill_switch (id, engaged, reason, updated_by, updated_at)
                VALUES (1, 0, '', 'system', '2026-12-21T00:00:00Z')
                """
            )

    # --- Kill switch ---
    def is_kill_switch_engaged(self) -> tuple[bool, str]:
        with self._connect() as conn:
            row = conn.execute("SELECT engaged, reason FROM kill_switch WHERE id = 1").fetchone()
            return (bool(row["engaged"]), str(row["reason"]))

    def set_kill_switch(self, engaged: bool, *, reason: str, updated_by: str, updated_at: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE kill_switch
                SET engaged = ?, reason = ?, updated_by = ?, updated_at = ?
                WHERE id = 1
                """,
                (1 if engaged else 0, reason, updated_by, updated_at),
            )

    # --- Checkpoints ---
    def save_checkpoint(
        self,
        *,
        thread_id: str,
        agent_id: str,
        last_step_id: str,
        in_flight_op_id: str | None,
        state: dict[str, Any],
        updated_at: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO checkpoints (thread_id, agent_id, last_step_id, in_flight_op_id, state_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    last_step_id = excluded.last_step_id,
                    in_flight_op_id = excluded.in_flight_op_id,
                    state_json = excluded.state_json,
                    updated_at = excluded.updated_at
                """,
                (thread_id, agent_id, last_step_id, in_flight_op_id, json.dumps(state), updated_at),
            )

    def get_checkpoint(self, thread_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM checkpoints WHERE thread_id = ?", (thread_id,)).fetchone()
            if row is None:
                return None
            return {
                "thread_id": row["thread_id"],
                "agent_id": row["agent_id"],
                "last_step_id": row["last_step_id"],
                "in_flight_op_id": row["in_flight_op_id"],
                "state": json.loads(row["state_json"]),
                "updated_at": row["updated_at"],
            }

    def list_in_flight_checkpoints(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM checkpoints WHERE in_flight_op_id IS NOT NULL ORDER BY updated_at ASC"
            ).fetchall()
            return [
                {
                    "thread_id": r["thread_id"],
                    "agent_id": r["agent_id"],
                    "last_step_id": r["last_step_id"],
                    "in_flight_op_id": r["in_flight_op_id"],
                    "state": json.loads(r["state_json"]),
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    # --- Idempotency & Locks ---
    def get_idempotent_result(self, op_type: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT result_json FROM idempotency_records WHERE op_type = ? AND idempotency_key = ?",
                (op_type, idempotency_key),
            ).fetchone()
            return json.loads(row["result_json"]) if row is not None else None

    def record_idempotent_result(
        self, op_type: str, idempotency_key: str, result: dict[str, Any], created_at: str
    ) -> bool:
        """Store idempotency result if absent; returns True if newly inserted."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_records (op_type, idempotency_key, result_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (op_type, idempotency_key, json.dumps(result), created_at),
            )
            return cur.rowcount == 1

    def acquire_lock(self, lock_key: str, owner_run_id: str, acquired_at: str) -> bool:
        """Take the lock, or take it over if its holder's lease has run out (the process died)."""
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO job_locks (lock_key, owner_run_id, acquired_at, lease_expires) VALUES (?, ?, ?, ?)
                ON CONFLICT(lock_key) DO UPDATE SET
                    owner_run_id = excluded.owner_run_id,
                    acquired_at = excluded.acquired_at,
                    lease_expires = excluded.lease_expires
                WHERE job_locks.lease_expires < ?
                """,
                (lock_key, owner_run_id, acquired_at, now + LEASE_SECONDS, now),
            )
            return cur.rowcount == 1

    def release_lock(self, lock_key: str, owner_run_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM job_locks WHERE lock_key = ? AND owner_run_id = ?",
                (lock_key, owner_run_id),
            )

    # --- Durable Queue ---
    def enqueue_job(
        self,
        *,
        queue_name: str,
        payload: dict[str, Any],
        created_at: str,
        dedup_key: str | None = None,
        max_attempts: int = 3,
    ) -> tuple[str, bool]:
        job_id = f"job-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO work_queue
                (job_id, queue_name, dedup_key, payload_json, status, attempts, max_attempts, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                """,
                (job_id, queue_name, dedup_key, json.dumps(payload), max_attempts, created_at, created_at),
            )
            if cur.rowcount == 0 and dedup_key is not None:
                row = conn.execute(
                    "SELECT job_id FROM work_queue WHERE queue_name = ? AND dedup_key = ?",
                    (queue_name, dedup_key),
                ).fetchone()
                return (str(row["job_id"]), False)
            return (job_id, True)

    def claim_pending_jobs(self, queue_name: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")  # two workers must not claim the same job
            rows = conn.execute(
                """
                SELECT * FROM work_queue
                WHERE queue_name = ? AND status = 'pending'
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (queue_name, limit),
            ).fetchall()
            jobs = []
            for r in rows:
                conn.execute(
                    "UPDATE work_queue SET status = 'in_flight', attempts = attempts + 1, lease_expires = ? WHERE job_id = ?",
                    (time.time() + LEASE_SECONDS, r["job_id"]),
                )
                jobs.append(
                    {
                        "job_id": r["job_id"],
                        "queue_name": r["queue_name"],
                        "payload": json.loads(r["payload_json"]),
                        "attempts": r["attempts"] + 1,
                        "max_attempts": r["max_attempts"],
                    }
                )
            return jobs

    def complete_job(self, job_id: str, updated_at: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE work_queue SET status = 'done', updated_at = ? WHERE job_id = ?",
                (updated_at, job_id),
            )

    def defer_job(self, job_id: str, updated_at: str) -> None:
        """Put a claimed job back untouched; waiting for a limit is not a failed attempt."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE work_queue SET status = 'pending', attempts = MAX(attempts - 1, 0), updated_at = ?
                WHERE job_id = ?
                """,
                (updated_at, job_id),
            )

    def expire_all_leases(self) -> None:
        """Only for startup, when no other process uses this database: earlier claims are all dead."""
        with self._connect() as conn:
            conn.execute("UPDATE work_queue SET lease_expires = 0 WHERE status = 'in_flight'")
            conn.execute("DELETE FROM job_locks")

    def requeue_abandoned_jobs(self, updated_at: str) -> int:
        """Return jobs claimed by a process that died to the queue, or dead-letter repeat offenders."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE work_queue
                SET status = CASE WHEN attempts >= max_attempts THEN 'dead_letter' ELSE 'pending' END,
                    dead_letter_reason = CASE WHEN attempts >= max_attempts THEN 'abandoned by crashed workers' END,
                    updated_at = ?
                WHERE status = 'in_flight' AND lease_expires < ?
                """,
                (updated_at, time.time()),
            )
            return cur.rowcount

    def fail_or_dead_letter_job(self, job_id: str, reason: str, updated_at: str) -> str:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts FROM work_queue WHERE job_id = ?", (job_id,)
            ).fetchone()
            new_status = "dead_letter" if row and row["attempts"] >= row["max_attempts"] else "pending"
            conn.execute(
                """
                UPDATE work_queue
                SET status = ?, dead_letter_reason = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (new_status, reason if new_status == "dead_letter" else None, updated_at, job_id),
            )
            return new_status

    def cleanup_done_jobs_only(self, queue_name: str) -> int:
        """Trim ONLY completed ('done') jobs; pending and in-flight jobs are never deleted."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM work_queue WHERE queue_name = ? AND status = 'done'",
                (queue_name,),
            )
            return cur.rowcount

    def queue_counts(self, queue_name: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as c FROM work_queue WHERE queue_name = ? GROUP BY status",
                (queue_name,),
            ).fetchall()
            return {r["status"]: int(r["c"]) for r in rows}

    # --- Spend ---
    def get_daily_spend(self, sim_day: str) -> float:
        with self._connect() as conn:
            row = conn.execute("SELECT total_usd FROM daily_spend WHERE sim_day = ?", (sim_day,)).fetchone()
            return float(row["total_usd"]) if row else 0.0

    def add_daily_spend(self, sim_day: str, cost_usd: float) -> float:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_spend (sim_day, total_usd) VALUES (?, ?)
                ON CONFLICT(sim_day) DO UPDATE SET total_usd = daily_spend.total_usd + excluded.total_usd
                """,
                (sim_day, cost_usd),
            )
            row = conn.execute("SELECT total_usd FROM daily_spend WHERE sim_day = ?", (sim_day,)).fetchone()
            return float(row["total_usd"])

    # --- Sandbox Mail, Approvals, Calls, Pilots ---
    def save_sandbox_mail(
        self,
        *,
        idempotency_key: str,
        direction: str,
        prospect_id: str,
        person_id: str,
        product_id: str,
        product_version: str,
        subject: str,
        body: str,
        quoted_price_usd: float | None,
        evidence_claim_ids: list[str],
        virtual_now: str,
    ) -> tuple[str, bool]:
        msg_id = f"msg-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO mail_sandbox
                (message_id, idempotency_key, direction, prospect_id, person_id, product_id,
                 product_version, subject, body, quoted_price_usd, evidence_claim_ids_json, virtual_now)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    idempotency_key,
                    direction,
                    prospect_id,
                    person_id,
                    product_id,
                    product_version,
                    subject,
                    body,
                    quoted_price_usd,
                    json.dumps(evidence_claim_ids),
                    virtual_now,
                ),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT message_id FROM mail_sandbox WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                return (str(row["message_id"]), False)
            return (msg_id, True)

    def has_mail(self, idempotency_key: str) -> str | None:
        """Return the message id if this mail was already saved."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT message_id FROM mail_sandbox WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            return str(row["message_id"]) if row else None

    def count_outreach(self, sim_day: str) -> int:
        """First mails and follow-ups sent on one simulated day. Answers to replies do not count."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c FROM mail_sandbox
                WHERE direction = 'outbound' AND substr(virtual_now, 1, 10) = ?
                  AND (idempotency_key LIKE 'first:%' OR idempotency_key LIKE 'followup:%')
                """,
                (sim_day,),
            ).fetchone()
            return int(row["c"])

    def list_sandbox_mails(self, prospect_id: str | None = None, direction: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM mail_sandbox WHERE 1=1"
        params: list[Any] = []
        if prospect_id:
            query += " AND prospect_id = ?"
            params.append(prospect_id)
        if direction:
            query += " AND direction = ?"
            params.append(direction)
        query += " ORDER BY virtual_now ASC, rowid ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def enqueue_approval(
        self,
        *,
        deal_id: str,
        prospect_id: str,
        person_id: str,
        product_id: str,
        kind: str,
        payload: dict[str, Any],
        created_at: str,
    ) -> tuple[str, bool]:
        """Enqueue owner approval idempotently per (deal_id, kind)."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT approval_id FROM approvals_queue WHERE deal_id = ? AND kind = ?",
                (deal_id, kind),
            ).fetchone()
            if existing is not None:
                return (str(existing["approval_id"]), False)
            approval_id = f"apr-{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO approvals_queue
                (approval_id, deal_id, prospect_id, person_id, product_id, kind, payload_json, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (approval_id, deal_id, prospect_id, person_id, product_id, kind, json.dumps(payload), created_at),
            )
            return (approval_id, True)

    def decide_approval(
        self, approval_id: str, *, status: str, owner_note: str, decided_at: str
    ) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE approvals_queue
                SET status = ?, owner_note = ?, decided_at = ?
                WHERE approval_id = ?
                """,
                (status, owner_note, decided_at, approval_id),
            )
            row = conn.execute(
                "SELECT * FROM approvals_queue WHERE approval_id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown approval_id: {approval_id}")
            d = dict(row)
            d["payload"] = json.loads(d.pop("payload_json"))
            return d

    def list_approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM approvals_queue"
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY created_at ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out.append(d)
            return out

    def book_call(
        self,
        *,
        idempotency_key: str,
        prospect_id: str,
        person_id: str,
        product_id: str,
        scheduled_for: str,
        reason: str,
        created_at: str,
    ) -> tuple[str, bool]:
        call_id = f"call-{uuid.uuid4().hex[:10]}"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO calendar_calls
                (call_id, idempotency_key, prospect_id, person_id, product_id, scheduled_for, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (call_id, idempotency_key, prospect_id, person_id, product_id, scheduled_for, reason, created_at),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT call_id FROM calendar_calls WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                return (str(row["call_id"]), False)
            return (call_id, True)

    def list_calls(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM calendar_calls ORDER BY created_at ASC").fetchall()]

    def upsert_pilot_order(
        self,
        *,
        order_id: str,
        deal_id: str,
        prospect_id: str,
        person_id: str,
        product_id: str,
        channel_type: str,
        state: str,
        stage: str,
        release: str | None,
        customer_notified_stage: str | None,
        now: str,
    ) -> tuple[dict[str, Any], bool]:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM pilot_orders WHERE deal_id = ?", (deal_id,)
            ).fetchone()
            if existing is not None:
                return (dict(existing), False)
            conn.execute(
                """
                INSERT INTO pilot_orders
                (order_id, deal_id, prospect_id, person_id, product_id, channel_type, state, stage, release, customer_notified_stage, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    deal_id,
                    prospect_id,
                    person_id,
                    product_id,
                    channel_type,
                    state,
                    stage,
                    release,
                    customer_notified_stage,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM pilot_orders WHERE order_id = ?", (order_id,)).fetchone()
            return (dict(row), True)

    def update_pilot_order(
        self,
        order_id: str,
        *,
        state: str,
        stage: str,
        release: str | None,
        customer_notified_stage: str | None,
        now: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pilot_orders
                SET state = ?, stage = ?, release = ?, customer_notified_stage = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (state, stage, release, customer_notified_stage, now, order_id),
            )

    def list_pilot_orders(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM pilot_orders ORDER BY created_at ASC").fetchall()]
