"""SQLite-backed task domain service for EES 2.0.

Tasks represent staff execution work linked to a guest-facing Ticket.
This module is a local demonstration implementation; it does not dispatch
work to real hotel systems or authenticate real staff identities.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

TASK_STATUSES = {
    "OPEN", "ACCEPTED", "IN_PROGRESS", "BLOCKED",
    "PENDING_REVIEW", "COMPLETED", "CANCELLED",
}
TASK_TRANSITIONS = {
    "OPEN": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"IN_PROGRESS", "BLOCKED", "CANCELLED"},
    "IN_PROGRESS": {"BLOCKED", "PENDING_REVIEW", "COMPLETED", "CANCELLED"},
    "BLOCKED": {"ACCEPTED", "IN_PROGRESS", "CANCELLED"},
    "PENDING_REVIEW": {"IN_PROGRESS", "COMPLETED", "CANCELLED"},
    "COMPLETED": set(),
    "CANCELLED": set(),
}
TASK_TYPES = {
    "REPAIR", "CLEANING", "FRONT_DESK_REVIEW",
    "BILLING_REVIEW", "SECURITY_REVIEW", "REFUND_POLICY_REVIEW", "REFUND_VERIFICATION",
    "REFUND_APPEAL_REVIEW", "REFUND_NEGOTIATION_RESPONSE", "OTHER",
}
DEPARTMENTS = {"ENGINEERING", "HOUSEKEEPING", "FRONT_DESK", "FINANCE", "MANAGEMENT"}
PRIORITIES = {"LOW", "NORMAL", "HIGH", "URGENT"}


class TaskService:
    """Task persistence, state transitions, idempotency and append-only events."""

    def __init__(self, db_path="data/tickets.sqlite3"):
        self.db_path = str(db_path)
        self._memory_connection = None
        if self.db_path == ":memory:":
            self._memory_connection = sqlite3.connect(
                ":memory:", timeout=10, check_same_thread=False
            )
            self._memory_connection.row_factory = sqlite3.Row
        else:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        if self._memory_connection is not None:
            conn = self._memory_connection
        else:
            conn = sqlite3.connect(self.db_path, timeout=10)
            conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connection(self, write=False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except Exception:
            if write:
                conn.rollback()
            raise
        finally:
            if self._memory_connection is None:
                conn.close()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _init_db(self):
        with self._connection(write=True) as conn:
            # TicketService owns the tickets table. TaskService deliberately does
            # not create a shadow ticket table; callers must initialize TicketService.
            ticket_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickets'"
            ).fetchone()
            if ticket_table is None:
                raise RuntimeError(
                    "tickets_table_missing: initialize TicketService before TaskService"
                )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    ticket_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    department TEXT NOT NULL,
                    assignee_id TEXT,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL,
                    status TEXT NOT NULL,
                    due_at TEXT,
                    result_summary TEXT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(ticket_id) REFERENCES tickets(ticket_id) ON DELETE RESTRICT
                )
            """)
            task_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "refund_case_id" not in task_columns:
                # Nullable relationship preserves all non-refund Tasks. SQLite
                # permits the parent table to be created later in startup order.
                # Keep the nullable reference as an application-validated
                # relationship: TaskService may initialize before RefundCaseService
                # creates its table, and generic Tasks must remain independent.
                conn.execute(
                    "ALTER TABLE tasks ADD COLUMN refund_case_id TEXT"
                )
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_refund_case
                ON tasks(refund_case_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_ticket_status
                ON tasks(ticket_id, status)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_department_status
                ON tasks(department, status)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS task_events (
                    sequence_no INTEGER NOT NULL,
                    event_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT,
                    actor_id TEXT NOT NULL,
                    actor_role TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT
                )
            """)
            event_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(task_events)").fetchall()
            }
            if "sequence_no" not in event_columns:
                conn.execute("ALTER TABLE task_events ADD COLUMN sequence_no INTEGER")
            # Backfill legacy or interrupted-migration rows deterministically.
            conn.execute("""
                UPDATE task_events
                SET sequence_no = (
                    SELECT COUNT(*)
                    FROM task_events AS earlier
                    WHERE earlier.task_id = task_events.task_id
                      AND earlier.rowid <= task_events.rowid
                )
                WHERE sequence_no IS NULL
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_task_events_sequence
                ON task_events(task_id, sequence_no)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_task_events_task_created
                ON task_events(task_id, created_at)
            """)
            # Events are append-only audit records. Enforce this at the database
            # boundary as well as by convention in the service API.
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_task_event_update
                BEFORE UPDATE ON task_events
                BEGIN
                    SELECT RAISE(ABORT, 'task_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_task_event_delete
                BEFORE DELETE ON task_events
                BEGIN
                    SELECT RAISE(ABORT, 'task_events_are_append_only');
                END
            """)

    @staticmethod
    def _task_row(row):
        return dict(row) if row else None

    def create_task(
        self, ticket_id, task_type, department, title,
        description="", priority="NORMAL", assignee_id=None,
        due_at=None, idempotency_key=None, actor_id="system",
        actor_role="SYSTEM", refund_case_id=None,
    ):
        ticket_id = str(ticket_id or "").strip()
        task_type = str(task_type or "OTHER").strip().upper()
        department = str(department or "").strip().upper()
        title = str(title or "").strip()
        description = str(description or "").strip()
        priority = str(priority or "NORMAL").strip().upper()
        if not ticket_id or not title:
            return {"ok": False, "error": "ticket_id_and_title_required"}
        if task_type not in TASK_TYPES:
            return {"ok": False, "error": "invalid_task_type"}
        followup_task = task_type in {
            "REFUND_APPEAL_REVIEW", "REFUND_NEGOTIATION_RESPONSE"
        }
        if followup_task and not str(refund_case_id or "").strip():
            return {"ok": False, "error": "refund_case_required_for_followup_task"}
        if department not in DEPARTMENTS:
            return {"ok": False, "error": "invalid_department"}
        if priority not in PRIORITIES:
            return {"ok": False, "error": "invalid_priority"}
        if not str(actor_id or "").strip():
            return {"ok": False, "error": "actor_required"}
        if not str(actor_role or "").strip():
            return {"ok": False, "error": "actor_role_required"}

        key = str(idempotency_key or uuid.uuid4())
        now = self._now()
        with self._connection(write=True) as conn:
            ticket = conn.execute(
                "SELECT ticket_id, status, duplicate_of_ticket_id FROM tickets WHERE ticket_id=?",
                (ticket_id,),
            ).fetchone()
            if ticket is None:
                return {"ok": False, "error": "ticket_not_found"}
            if refund_case_id is not None:
                case = conn.execute(
                    "SELECT refund_case_id, ticket_id FROM refund_cases WHERE refund_case_id=?",
                    (str(refund_case_id),),
                ).fetchone()
                if case is None:
                    return {"ok": False, "error": "refund_case_not_found"}
                if case["ticket_id"] != ticket_id:
                    return {"ok": False, "error": "refund_case_ticket_mismatch"}
            if ticket["duplicate_of_ticket_id"]:
                return {
                    "ok": False, "error": "duplicate_ticket_read_only",
                    "canonical_ticket_id": ticket["duplicate_of_ticket_id"],
                }

            # Resolve retries before checking current ticket status: a request
            # that already created a task must remain safely replayable even
            # if the parent Ticket was subsequently closed or cancelled.
            existing = conn.execute(
                "SELECT * FROM tasks WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing:
                if (
                    existing["ticket_id"] != ticket_id
                    or existing["task_type"] != task_type
                    or existing["refund_case_id"] != (
                        str(refund_case_id) if refund_case_id is not None else None
                    )
                ):
                    return {"ok": False, "error": "idempotency_key_conflict"}
                return {
                    "ok": True, "created": False,
                    "deduplicated_by": "idempotency_key",
                    "task": self._task_row(existing),
                }

            if ticket["status"] in {"RESOLVED", "CLOSED", "CANCELLED"} and not followup_task:
                return {"ok": False, "error": "ticket_not_open_for_tasks"}

            task_id = "TSK-" + uuid.uuid4().hex[:10].upper()
            conn.execute("""
                INSERT INTO tasks (
                    task_id, ticket_id, task_type, department, assignee_id,
                    title, description, priority, status, due_at, result_summary,
                    idempotency_key, created_at, updated_at, refund_case_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                task_id, ticket_id, task_type, department, assignee_id,
                title, description, priority, "OPEN", due_at, None,
                key, now, now, str(refund_case_id) if refund_case_id is not None else None,
            ))
            sequence_no = conn.execute(
                "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM task_events WHERE task_id=?",
                (task_id,),
            ).fetchone()[0]
            conn.execute("""
                INSERT INTO task_events (
                    sequence_no, event_id, task_id, event_type, from_status, to_status,
                    actor_id, actor_role, payload_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                sequence_no, "TEV-" + uuid.uuid4().hex[:12].upper(), task_id,
                "TASK_CREATED", None, "OPEN", str(actor_id), str(actor_role).upper(),
                json.dumps({
                    "ticket_id": ticket_id, "department": department,
                    "task_type": task_type,
                    "refund_case_id": str(refund_case_id) if refund_case_id is not None else None,
                }, ensure_ascii=False),
                now,
            ))
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            return {"ok": True, "created": True, "task": self._task_row(row)}

    def get_task(self, task_id):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (str(task_id),)
            ).fetchone()
        return self._task_row(row)

    def list_tasks(
        self, ticket_id=None, department=None, assignee_id=None, status=None,
        limit=100, include_duplicate_tickets=False, refund_case_id=None,
    ):
        clauses = []
        params = []
        for column, value in (
            ("t.ticket_id", ticket_id),
            ("t.department", str(department).upper() if department else None),
            ("t.assignee_id", assignee_id),
            ("t.status", str(status).upper() if status else None),
            ("t.refund_case_id", refund_case_id),
        ):
            if value is not None:
                clauses.append(column + "=?")
                params.append(str(value))
        if not include_duplicate_tickets:
            clauses.append("tk.duplicate_of_ticket_id IS NULL")
        sql = (
            "SELECT t.* FROM tasks AS t "
            "JOIN tickets AS tk ON tk.ticket_id=t.ticket_id"
        )
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY t.created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._task_row(row) for row in rows]

    def transition_task(
        self, task_id, new_status, actor_id, actor_role,
        note="", assignee_id=None, result_summary=None, result_evidence=None,
    ):
        new_status = str(new_status or "").strip().upper()
        actor_id = str(actor_id or "").strip()
        actor_role = str(actor_role or "").strip().upper()
        if new_status not in TASK_STATUSES:
            return {"ok": False, "error": "invalid_status"}
        if not actor_id or not actor_role:
            return {"ok": False, "error": "actor_and_role_required"}
        if new_status == "COMPLETED" and not str(result_summary or "").strip():
            return {"ok": False, "error": "result_summary_required"}

        evidence = result_evidence or {}
        if new_status == "COMPLETED":
            with self._connection() as conn:
                task_type_row = conn.execute(
                    "SELECT task_type FROM tasks WHERE task_id=?", (str(task_id),)
                ).fetchone()
            if task_type_row is None:
                return {"ok": False, "error": "not_found"}
            task_type = task_type_row["task_type"]
            required_evidence = {
                "REFUND_POLICY_REVIEW": (
                    "policy_id", "policy_version", "source_reference", "conclusion"
                ),
                "REFUND_VERIFICATION": (
                    "paid_amount_cents", "already_refunded_amount_cents",
                    "refundable_amount_cents", "currency", "verification_reference", "conclusion"
                ),
                "REFUND_APPEAL_REVIEW": (
                    "appeal_id", "reviewer_id", "review_decision", "review_note",
                    "evidence_assessment", "next_action"
                ),
                "REFUND_NEGOTIATION_RESPONSE": (
                    "negotiation_id", "source_response_event_id",
                    "offer_summary", "next_action", "staff_actor_id"
                ),
            }.get(task_type, ())
            if required_evidence:
                if not isinstance(evidence, dict):
                    return {"ok": False, "error": "structured_evidence_required"}
                missing_evidence = [
                    key for key in required_evidence
                    if evidence.get(key) is None or str(evidence.get(key)).strip() == ""
                ]
                if missing_evidence:
                    return {
                        "ok": False, "error": "refund_evidence_incomplete",
                        "missing_fields": missing_evidence,
                    }
                if task_type == "REFUND_APPEAL_REVIEW":
                    assessment = evidence.get("evidence_assessment")
                    if not isinstance(assessment, list) or not assessment:
                        return {"ok": False, "error": "appeal_evidence_assessment_required"}
                    if str(evidence.get("review_decision", "")).upper() not in {"APPROVE", "REJECT"}:
                        return {"ok": False, "error": "invalid_appeal_review_decision"}
                if task_type == "REFUND_NEGOTIATION_RESPONSE":
                    has_quote = bool(evidence.get("offer_quote_id") and evidence.get("quote_version"))
                    explanation_only = bool(str(evidence.get("no_quote_reason") or "").strip())
                    if not (has_quote or explanation_only):
                        return {"ok": False, "error": "negotiation_quote_or_reason_required"}
                if task_type == "REFUND_VERIFICATION":
                    try:
                        amounts = (
                            int(evidence["paid_amount_cents"]),
                            int(evidence["already_refunded_amount_cents"]),
                            int(evidence["refundable_amount_cents"]),
                        )
                        if any(value < 0 for value in amounts):
                            raise ValueError("negative_amount")
                        if amounts[1] > amounts[0] or amounts[2] > amounts[0] - amounts[1]:
                            raise ValueError("refund_amount_exceeds_balance")
                    except (TypeError, ValueError):
                        return {"ok": False, "error": "refund_amount_evidence_invalid"}

        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute("""
                SELECT t.*, tk.duplicate_of_ticket_id
                FROM tasks AS t
                JOIN tickets AS tk ON tk.ticket_id=t.ticket_id
                WHERE t.task_id=?
            """, (str(task_id),)).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found"}
            if row["duplicate_of_ticket_id"]:
                return {
                    "ok": False, "error": "duplicate_ticket_task_read_only",
                    "canonical_ticket_id": row["duplicate_of_ticket_id"],
                }
            current = row["status"]
            if new_status not in TASK_TRANSITIONS.get(current, set()):
                return {
                    "ok": False, "error": "invalid_transition",
                    "current_status": current,
                }
            next_assignee = assignee_id if assignee_id is not None else row["assignee_id"]
            next_result = result_summary if result_summary is not None else row["result_summary"]
            conn.execute("""
                UPDATE tasks
                SET status=?, assignee_id=?, result_summary=?, updated_at=?
                WHERE task_id=?
            """, (new_status, next_assignee, next_result, now, str(task_id)))
            payload = {
                "note": str(note or ""),
                "assignee_id": next_assignee,
                "result_summary": next_result,
                "result_evidence": evidence if new_status == "COMPLETED" else None,
            }
            sequence_no = conn.execute(
                "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM task_events WHERE task_id=?",
                (str(task_id),),
            ).fetchone()[0]
            conn.execute("""
                INSERT INTO task_events (
                    sequence_no, event_id, task_id, event_type, from_status, to_status,
                    actor_id, actor_role, payload_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                sequence_no, "TEV-" + uuid.uuid4().hex[:12].upper(), str(task_id),
                "TASK_STATUS_CHANGED", current, new_status, actor_id, actor_role,
                json.dumps(payload, ensure_ascii=False), now,
            ))
            updated = conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (str(task_id),)
            ).fetchone()
            return {"ok": True, "task": self._task_row(updated)}

    def list_events(self, task_id):
        with self._connection() as conn:
            rows = conn.execute("""
                SELECT * FROM task_events
                WHERE task_id=? ORDER BY sequence_no ASC
            """, (str(task_id),)).fetchall()
        events = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            events.append(item)
        return events
