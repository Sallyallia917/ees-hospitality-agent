"""SQLite-backed service tickets for the EES demonstration.

Synthetic/demo workflow only: no real PMS, CRM, notification or dispatch integration.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

STATUSES = {
    "SUBMITTED", "ASSIGNED", "PROCESSING", "PENDING_USER",
    "RESOLVED", "CANCELLED", "CLOSED", "ESCALATED",
}
ACTIVE_STATUSES = {
    "SUBMITTED", "ASSIGNED", "PROCESSING", "PENDING_USER", "ESCALATED",
}
TERMINAL_STATUSES = {"RESOLVED", "CANCELLED", "CLOSED"}

# Terminal states cannot be reopened. RESOLVED may only be archived as CLOSED.
TRANSITIONS = {
    "SUBMITTED": {"ASSIGNED", "PROCESSING", "ESCALATED", "CANCELLED"},
    "ASSIGNED": {"PROCESSING", "PENDING_USER", "ESCALATED", "CANCELLED"},
    "PROCESSING": {"PENDING_USER", "RESOLVED", "ESCALATED", "CANCELLED"},
    "PENDING_USER": {"PROCESSING", "ESCALATED", "CLOSED", "CANCELLED"},
    "ESCALATED": {"ASSIGNED", "PROCESSING", "RESOLVED", "CANCELLED"},
    "RESOLVED": {"CLOSED"},
    "CANCELLED": set(),
    "CLOSED": set(),
}

# MECE primary categories. Legacy issue labels are normalized for backward compatibility.
CATEGORIES = {
    "TRANSACTION_ORDER", "STAY_SERVICE", "COMPLAINT_EXPERIENCE",
    "BILLING_DOCUMENT", "CONSULTATION_OTHER",
}
LEGACY_CATEGORY_MAP = {
    "REFUND_REQUEST": "TRANSACTION_ORDER", "BOOKING_ISSUE": "TRANSACTION_ORDER",
    "CLEANING": "STAY_SERVICE", "ROOM_SERVICE": "STAY_SERVICE", "MAINTENANCE": "STAY_SERVICE",
    "COMPLAINT": "COMPLAINT_EXPERIENCE", "OTHER": "CONSULTATION_OTHER",
}
ISSUE_TYPES = {
    "BOOKING_ERROR", "CANCELLATION_REFUND", "ROOM_CLEANING", "ROOM_MAINTENANCE",
    "ROOM_AMENITY", "NOISE", "MERCHANT_COMPLAINT", "SERVICE_COMPLAINT",
    "FACILITY_COMPLAINT", "HYGIENE_COMPLAINT", "INVOICE",
    "UNAUTHORIZED_ROOM_ENTRY", "SAFETY_INCIDENT", "OTHER",
}
LEGACY_ISSUE_TYPE_MAP = {
    "REFUND_REQUEST": "CANCELLATION_REFUND",
    "BOOKING_ISSUE": "BOOKING_ERROR",
    "CLEANING": "ROOM_CLEANING",
    "ROOM_SERVICE": "ROOM_AMENITY",
    "MAINTENANCE": "ROOM_MAINTENANCE",
    "COMPLAINT": "SERVICE_COMPLAINT",
}
PRIORITIES = {"LOW", "NORMAL", "HIGH", "URGENT"}


def normalize_category(category):
    value = str(category or "CONSULTATION_OTHER").strip().upper()
    return LEGACY_CATEGORY_MAP.get(value, value)


def normalize_issue_type(issue_type, fallback="OTHER"):
    value = str(issue_type or fallback).strip().upper()
    value = LEGACY_ISSUE_TYPE_MAP.get(value, value)
    return value if value in ISSUE_TYPES else "OTHER"


class TicketService:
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
            return self._memory_connection
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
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

    def _init_db(self):
        with self._connection(write=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    guest_id TEXT NOT NULL,
                    booking_id TEXT,
                    category TEXT NOT NULL,
                    description TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    status TEXT NOT NULL,
                    assigned_to TEXT,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    history_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    operation_id TEXT,
                    issue_type TEXT,
                    duplicate_of_ticket_id TEXT REFERENCES tickets(ticket_id) ON DELETE RESTRICT
                )
            """)
            columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(tickets)").fetchall()
            }
            if "metadata_json" not in columns:
                conn.execute(
                    "ALTER TABLE tickets ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "operation_id" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN operation_id TEXT")
            if "issue_type" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN issue_type TEXT")
            if "duplicate_of_ticket_id" not in columns:
                conn.execute(
                    "ALTER TABLE tickets ADD COLUMN duplicate_of_ticket_id TEXT "
                    "REFERENCES tickets(ticket_id) ON DELETE RESTRICT"
                )

            # Backfill the new authoritative column without changing ticket IDs or history.
            rows = conn.execute(
                "SELECT ticket_id, category, metadata_json, issue_type FROM tickets"
            ).fetchall()
            for row in rows:
                if row["issue_type"]:
                    issue_type = normalize_issue_type(row["issue_type"])
                else:
                    try:
                        metadata = json.loads(row["metadata_json"] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        metadata = {}
                    fallback = LEGACY_ISSUE_TYPE_MAP.get(
                        str(row["category"] or "").upper(), "OTHER"
                    )
                    issue_type = normalize_issue_type(metadata.get("issue_type"), fallback)
                conn.execute(
                    "UPDATE tickets SET issue_type=? WHERE ticket_id=?",
                    (issue_type, row["ticket_id"]),
                )

            duplicates = conn.execute("""
                SELECT booking_id, issue_type, COUNT(*) AS total,
                       GROUP_CONCAT(ticket_id, ',') AS ticket_ids
                FROM tickets
                WHERE booking_id IS NOT NULL AND TRIM(booking_id) <> ''
                  AND status IN ('SUBMITTED', 'ASSIGNED', 'PROCESSING',
                                 'PENDING_USER', 'ESCALATED')
                GROUP BY booking_id, issue_type
                HAVING COUNT(*) > 1
            """).fetchall()
            if duplicates:
                details = [
                    {
                        "booking_id": row["booking_id"],
                        "issue_type": row["issue_type"],
                        "ticket_ids": row["ticket_ids"],
                    }
                    for row in duplicates
                ]
                raise RuntimeError(
                    "Cannot enable active-ticket uniqueness; resolve legacy duplicates first: "
                    + json.dumps(details, ensure_ascii=False)
                )

            # Permanent uniqueness applies only to canonical tickets. During a
            # legacy migration window duplicates may still exist; keep the app
            # bootable and let the explicit migration script reconcile them.
            canonical_duplicates = conn.execute("""
                SELECT booking_id, issue_type, COUNT(*) AS total
                FROM tickets
                WHERE booking_id IS NOT NULL AND TRIM(booking_id) <> ''
                  AND issue_type IS NOT NULL
                  AND duplicate_of_ticket_id IS NULL
                GROUP BY booking_id, issue_type
                HAVING COUNT(*) > 1
            """).fetchall()
            if not canonical_duplicates:
                conn.execute("""
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_canonical_ticket_booking_issue
                    ON tickets (booking_id, issue_type)
                    WHERE booking_id IS NOT NULL
                      AND TRIM(booking_id) <> ''
                      AND issue_type IS NOT NULL
                      AND duplicate_of_ticket_id IS NULL
                """)
                conn.execute("DROP INDEX IF EXISTS uq_active_ticket_booking_issue")

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _cancel_open_tasks_or_require_review(
        conn, ticket_id, actor_id, note, now, actor_role="TICKET_ACTOR"
    ):
        """Cancel only unclaimed OPEN Tasks; never silently stop operational work."""
        tasks_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        if tasks_table is None:
            return None

        rows = conn.execute(
            "SELECT task_id, status FROM tasks WHERE ticket_id=? ORDER BY created_at, task_id",
            (str(ticket_id),),
        ).fetchall()
        review_rows = [row for row in rows if row["status"] not in {"OPEN", "CANCELLED"}]
        if review_rows:
            return {
                "ok": False,
                "error": "manual_review_required",
                "pending_task_count": len(review_rows),
                "task_statuses": sorted({row["status"] for row in review_rows}),
            }

        for row in rows:
            if row["status"] != "OPEN":
                continue
            task_id = row["task_id"]
            sequence_no = conn.execute(
                "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM task_events WHERE task_id=?",
                (task_id,),
            ).fetchone()[0]
            conn.execute(
                "UPDATE tasks SET status='CANCELLED', updated_at=? WHERE task_id=? AND status='OPEN'",
                (now, task_id),
            )
            conn.execute("""
                INSERT INTO task_events (
                    sequence_no, event_id, task_id, event_type, from_status, to_status,
                    actor_id, actor_role, payload_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                sequence_no, "TEV-" + uuid.uuid4().hex[:12].upper(), task_id,
                "TASK_STATUS_CHANGED", "OPEN", "CANCELLED", str(actor_id),
                str(actor_role or "TICKET_ACTOR").upper(),
                json.dumps({
                    "note": str(note or ""),
                    "reason": "TICKET_CANCELLED",
                }, ensure_ascii=False),
                now,
            ))
        return None

    def create_ticket(
        self, guest_id, description, category="OTHER", booking_id=None,
        priority="NORMAL", idempotency_key=None, metadata=None, operation_id=None,
    ):
        if not guest_id or not str(guest_id).strip():
            return {"ok": False, "error": "guest_identity_required"}
        description = str(description or "").strip()
        if not description:
            return {"ok": False, "error": "description_required"}

        original_category = str(category or "OTHER").strip().upper()
        category = normalize_category(original_category)
        priority = str(priority or "NORMAL").strip().upper()
        metadata = dict(metadata or {})
        inferred_issue_type = LEGACY_ISSUE_TYPE_MAP.get(original_category, "OTHER")
        issue_type = normalize_issue_type(metadata.get("issue_type"), inferred_issue_type)
        metadata["issue_type"] = issue_type
        if category not in CATEGORIES or priority not in PRIORITIES:
            return {"ok": False, "error": "invalid_category_or_priority"}

        normalized_booking_id = (
            str(booking_id).strip() if booking_id is not None and str(booking_id).strip()
            else None
        )
        key = str(idempotency_key or uuid.uuid4())
        now = self._now()

        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM tickets WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing:
                return {
                    "ok": True, "created": False, "deduplicated_by": "idempotency_key",
                    "ticket": self._row(existing),
                }

            if normalized_booking_id:
                existing = conn.execute("""
                    SELECT * FROM tickets
                    WHERE booking_id=? AND issue_type=?
                      AND duplicate_of_ticket_id IS NULL
                    ORDER BY created_at ASC, ticket_id ASC LIMIT 1
                """, (normalized_booking_id, issue_type)).fetchone()
                if existing:
                    return {
                        "ok": True, "created": False, "deduplicated_by": "booking_issue",
                        "ticket": self._row(existing),
                    }

            ticket_id = "TKT-" + uuid.uuid4().hex[:10].upper()
            history = [{
                "status": "SUBMITTED", "at": now, "actor": "guest",
                "note": "ticket_created",
            }]
            conn.execute("""INSERT INTO tickets (
                ticket_id, guest_id, booking_id, category, description, priority, status,
                assigned_to, idempotency_key, created_at, updated_at, history_json,
                metadata_json, operation_id, issue_type
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                ticket_id, str(guest_id), normalized_booking_id, category, description,
                priority, "SUBMITTED", None, key, now, now,
                json.dumps(history, ensure_ascii=False),
                json.dumps(metadata, ensure_ascii=False), operation_id, issue_type,
            ))
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
            return {"ok": True, "created": True, "ticket": self._row(row)}

    def list_active_tickets(self, guest_id, booking_id=None, limit=10):
        """List only the authenticated guest's active tickets."""
        sql = """
            SELECT * FROM tickets
            WHERE guest_id=?
              AND duplicate_of_ticket_id IS NULL
              AND status IN ('SUBMITTED', 'ASSIGNED', 'PROCESSING',
                             'PENDING_USER', 'ESCALATED')
        """
        params = [str(guest_id)]
        if booking_id:
            sql += " AND booking_id=?"
            params.append(str(booking_id))
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 50)))
        with self._connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row(row) for row in rows]

    def withdraw_guest_ticket(self, ticket_id, guest_id, note="住客撤回申请"):
        """Allow the owner to withdraw only a not-yet-assigned ticket."""
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=? AND guest_id=?",
                (str(ticket_id), str(guest_id)),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found"}
            if row["status"] != "SUBMITTED":
                return {
                    "ok": False, "error": "manual_review_required",
                    "status": row["status"],
                }
            now = self._now()
            task_guard = self._cancel_open_tasks_or_require_review(
                conn, ticket_id, guest_id, note or "住客撤回申请", now,
                actor_role="GUEST",
            )
            if task_guard is not None:
                return task_guard
            history = json.loads(row["history_json"])
            history.append({
                "status": "CANCELLED", "at": now, "actor": "guest",
                "note": str(note or "住客撤回申请"),
            })
            conn.execute(
                "UPDATE tickets SET status='CANCELLED', updated_at=?, history_json=? WHERE ticket_id=?",
                (now, json.dumps(history, ensure_ascii=False), str(ticket_id)),
            )
            updated = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (str(ticket_id),)
            ).fetchone()
            return {"ok": True, "ticket": self._row(updated)}

    def append_ticket_note(self, ticket_id, guest_id, note):
        """Append a guest note to an active ticket without changing its status."""
        note = str(note or "").strip()
        if not note:
            return {"ok": False, "error": "note_required"}
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=? AND guest_id=?",
                (str(ticket_id), str(guest_id)),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found"}
            if row["status"] not in ACTIVE_STATUSES:
                return {"ok": False, "error": "ticket_not_active", "status": row["status"]}
            history = json.loads(row["history_json"])
            history.append({
                "event": "GUEST_NOTE_ADDED", "at": self._now(),
                "actor": "guest", "note": note,
            })
            conn.execute(
                "UPDATE tickets SET updated_at=?, history_json=? WHERE ticket_id=?",
                (self._now(), json.dumps(history, ensure_ascii=False), str(ticket_id)),
            )
            updated = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (str(ticket_id),)
            ).fetchone()
            return {"ok": True, "ticket": self._row(updated)}

    def get_ticket_by_booking_issue(self, booking_id, issue_type, guest_id=None):
        """Return the canonical ticket for a booking/issue pair in any lifecycle state."""
        normalized_issue_type = normalize_issue_type(issue_type)
        sql = """
            SELECT * FROM tickets
            WHERE booking_id=? AND issue_type=?
              AND duplicate_of_ticket_id IS NULL
        """
        params = [str(booking_id), normalized_issue_type]
        if guest_id is not None:
            sql += " AND guest_id=?"
            params.append(str(guest_id))
        sql += " ORDER BY created_at ASC, ticket_id ASC LIMIT 1"
        with self._connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._row(row) if row else None

    def get_active_ticket(self, booking_id, issue_type, guest_id=None):
        """Backward-compatible active-only lookup; new flows should use canonical lookup."""
        item = self.get_ticket_by_booking_issue(booking_id, issue_type, guest_id)
        return item if item and item.get("status") in ACTIVE_STATUSES else None

    def get_canonical_ticket_by_id(self, ticket_id, guest_id=None):
        """Resolve a historical duplicate ID to its canonical Ticket, owner-scoped."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (str(ticket_id),)
            ).fetchone()
            if row is None or (guest_id is not None and row["guest_id"] != str(guest_id)):
                return None
            canonical_id = row["duplicate_of_ticket_id"]
            if canonical_id:
                row = conn.execute(
                    "SELECT * FROM tickets WHERE ticket_id=? AND duplicate_of_ticket_id IS NULL",
                    (str(canonical_id),),
                ).fetchone()
        if row is None or (guest_id is not None and row["guest_id"] != str(guest_id)):
            return None
        return self._row(row)

    def get_ticket(self, ticket_id, guest_id=None, staff=False):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
        if row is None or (not staff and (not guest_id or row["guest_id"] != str(guest_id))):
            return {"ok": False, "error": "not_found"}
        return {"ok": True, "ticket": self._row(row)}

    def list_tickets(self, guest_id=None, staff=False, limit=100, include_duplicates=False):
        with self._connection() as conn:
            where = "" if include_duplicates else " WHERE duplicate_of_ticket_id IS NULL"
            if staff:
                rows = conn.execute(
                    "SELECT * FROM tickets" + where + " ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                sql = "SELECT * FROM tickets WHERE guest_id=?"
                if not include_duplicates:
                    sql += " AND duplicate_of_ticket_id IS NULL"
                sql += " ORDER BY created_at DESC LIMIT ?"
                rows = conn.execute(sql, (str(guest_id or ""), int(limit))).fetchall()
        return [self._row(row) for row in rows]

    def update_ticket(self, ticket_id, status, actor, note="", assigned_to=None):
        status = str(status or "").strip().upper()
        if status not in STATUSES:
            return {"ok": False, "error": "invalid_status"}
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found"}
            current = row["status"]
            if status not in TRANSITIONS.get(current, set()):
                return {
                    "ok": False, "error": "invalid_transition",
                    "current_status": current,
                }
            now = self._now()
            if status == "CANCELLED":
                task_guard = self._cancel_open_tasks_or_require_review(
                    conn, ticket_id, actor, note, now
                )
                if task_guard is not None:
                    return task_guard

            # A Ticket with operational Tasks cannot be resolved while any
            # Task remains incomplete. Keep legacy Ticket-only flows working
            # when the tasks table has not been introduced or no Tasks exist.
            if status == "RESOLVED":
                tasks_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
                ).fetchone()
                if tasks_table is not None:
                    pending = conn.execute(
                        "SELECT COUNT(*) FROM tasks WHERE ticket_id=? AND status != 'COMPLETED'",
                        (str(ticket_id),),
                    ).fetchone()[0]
                    if pending:
                        return {
                            "ok": False,
                            "error": "tasks_not_completed",
                            "pending_task_count": pending,
                        }
            history = json.loads(row["history_json"])
            history.append({
                "status": status, "at": now, "actor": str(actor),
                "note": str(note or ""), "assigned_to": assigned_to,
            })
            conn.execute("""UPDATE tickets SET status=?, assigned_to=COALESCE(?, assigned_to),
                updated_at=?, history_json=? WHERE ticket_id=?""", (
                status, assigned_to, now,
                json.dumps(history, ensure_ascii=False), ticket_id,
            ))
            updated = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)
            ).fetchone()
            return {"ok": True, "ticket": self._row(updated)}

    @staticmethod
    def _row(row):
        item = dict(row)
        item["history"] = json.loads(item.pop("history_json"))
        item["metadata"] = json.loads(item.pop("metadata_json", "{}") or "{}")
        item["metadata"]["issue_type"] = item.get("issue_type") or item["metadata"].get("issue_type")
        return item
