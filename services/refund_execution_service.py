"""Auditable refund execution attempts; simulation only, no payment gateway calls."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


EXECUTION_STATUSES = {
    "NOT_SUBMITTED", "SUBMITTING", "SUBMITTED", "PROCESSING",
    "UNKNOWN", "SUCCEEDED", "FAILED", "CANCELLED",
}


class RefundExecutionService:
    """Persist each execution attempt independently and fail closed on ambiguity."""

    def __init__(self, db_path="data/tickets.sqlite3"):
        self.db_path = str(db_path)
        self._memory = None
        if self.db_path == ":memory:":
            self._memory = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory.row_factory = sqlite3.Row
        else:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self):
        conn = self._memory or sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _connection(self, write=False):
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
            if self._memory is None:
                conn.close()

    @staticmethod
    def _now():
        return datetime.now(timezone.utc)

    @staticmethod
    def _row(row):
        if row is None:
            return None
        item = dict(row)
        item["request_snapshot"] = json.loads(item.pop("request_snapshot_json") or "{}")
        item["result_snapshot"] = json.loads(item.pop("result_snapshot_json") or "{}")
        return item

    def _init_db(self):
        with self._connection(write=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='refund_quotes'"
            ).fetchone():
                raise RuntimeError("refund_quotes_table_required_before_execution_service")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_executions (
                    execution_id TEXT PRIMARY KEY,
                    refund_case_id TEXT NOT NULL,
                    quote_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    execution_status TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                    currency TEXT NOT NULL CHECK(length(currency) = 3),
                    idempotency_key TEXT NOT NULL UNIQUE,
                    channel_request_id TEXT,
                    request_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    result_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(refund_case_id, attempt_no),
                    FOREIGN KEY(refund_case_id)
                        REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT,
                    FOREIGN KEY(quote_id)
                        REFERENCES refund_quotes(quote_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_refund_executions_case_attempt
                ON refund_executions(refund_case_id, attempt_no)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_execution_events (
                    sequence_no INTEGER NOT NULL,
                    event_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(execution_id)
                        REFERENCES refund_executions(execution_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_execution_events_sequence
                ON refund_execution_events(execution_id, sequence_no)
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_execution_event_update
                BEFORE UPDATE ON refund_execution_events BEGIN
                    SELECT RAISE(ABORT, 'refund_execution_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_execution_event_delete
                BEFORE DELETE ON refund_execution_events BEGIN
                    SELECT RAISE(ABORT, 'refund_execution_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_execution_terms_rewrite
                BEFORE UPDATE OF refund_case_id, quote_id, attempt_no, amount_cents,
                    currency, idempotency_key, request_snapshot_json, created_by, created_at
                ON refund_executions BEGIN
                    SELECT RAISE(ABORT, 'refund_execution_request_is_immutable');
                END
            """)

    def _append_event(self, conn, execution_id, event_type, actor_id, payload, now):
        sequence = conn.execute(
            "SELECT COALESCE(MAX(sequence_no), 0) + 1 FROM refund_execution_events "
            "WHERE execution_id=?", (execution_id,)
        ).fetchone()[0]
        conn.execute("""
            INSERT INTO refund_execution_events
                (sequence_no, event_id, execution_id, event_type, actor_id,
                 payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            sequence, "RXX-" + uuid.uuid4().hex[:12].upper(), execution_id,
            event_type, str(actor_id),
            json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            now.isoformat(timespec="seconds"),
        ))

    def create_attempt(self, quote_id, actor_id, idempotency_key, request_snapshot=None):
        if not str(actor_id or "").strip():
            return {"ok": False, "error": "actor_required"}
        key = str(idempotency_key or "").strip()
        if not key:
            return {"ok": False, "error": "idempotency_key_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            duplicate = conn.execute(
                "SELECT * FROM refund_executions WHERE idempotency_key=?", (key,)
            ).fetchone()
            if duplicate:
                if duplicate["quote_id"] != str(quote_id):
                    return {"ok": False, "error": "execution_idempotency_conflict"}
                return {"ok": True, "created": False, "execution": self._row(duplicate)}
            quote = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (str(quote_id),)
            ).fetchone()
            if quote is None:
                return {"ok": False, "error": "quote_not_found"}
            if quote["quote_status"] != "ACCEPTED":
                return {"ok": False, "error": "accepted_quote_required"}
            if datetime.fromisoformat(quote["expires_at"]) <= now:
                return {"ok": False, "error": "accepted_quote_expired"}
            active = conn.execute("""
                SELECT execution_id, execution_status FROM refund_executions
                WHERE refund_case_id=? AND execution_status IN
                    ('NOT_SUBMITTED','SUBMITTING','SUBMITTED','PROCESSING','UNKNOWN')
                LIMIT 1
            """, (quote["refund_case_id"],)).fetchone()
            if active:
                return {"ok": False, "error": "active_execution_exists",
                        "active_execution_id": active["execution_id"],
                        "active_execution_status": active["execution_status"]}
            latest = conn.execute(
                "SELECT COALESCE(MAX(attempt_no),0) FROM refund_executions "
                "WHERE refund_case_id=?", (quote["refund_case_id"],)
            ).fetchone()[0]
            execution_id = "RFX-" + uuid.uuid4().hex[:12].upper()
            timestamp = now.isoformat(timespec="seconds")
            conn.execute("""
                INSERT INTO refund_executions (
                    execution_id, refund_case_id, quote_id, attempt_no,
                    execution_status, amount_cents, currency, idempotency_key,
                    request_snapshot_json, result_snapshot_json, created_by,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'NOT_SUBMITTED', ?, ?, ?, ?, '{}', ?, ?, ?)
            """, (
                execution_id, quote["refund_case_id"], quote_id, int(latest) + 1,
                quote["amount_cents"], quote["currency"], key,
                json.dumps(request_snapshot or {}, ensure_ascii=False, sort_keys=True),
                str(actor_id), timestamp, timestamp,
            ))
            self._append_event(conn, execution_id, "EXECUTION_CREATED", actor_id, {
                "status": "NOT_SUBMITTED", "quote_id": quote_id,
                "amount_cents": quote["amount_cents"], "currency": quote["currency"],
                "attempt_no": int(latest) + 1,
            }, now)
            row = conn.execute(
                "SELECT * FROM refund_executions WHERE execution_id=?", (execution_id,)
            ).fetchone()
            return {"ok": True, "created": True, "execution": self._row(row)}

    def _transition(self, conn, row, target, actor_id, event_type, payload, now,
                    channel_request_id=None, result_snapshot=None):
        timestamp = now.isoformat(timespec="seconds")
        conn.execute("""
            UPDATE refund_executions
            SET execution_status=?, channel_request_id=COALESCE(?, channel_request_id),
                result_snapshot_json=?, updated_at=?
            WHERE execution_id=?
        """, (
            target, channel_request_id,
            json.dumps(result_snapshot or {}, ensure_ascii=False, sort_keys=True),
            timestamp, row["execution_id"],
        ))
        self._append_event(conn, row["execution_id"], event_type, actor_id, {
            "from_status": row["execution_status"], "to_status": target, **(payload or {})
        }, now)
        updated = conn.execute(
            "SELECT * FROM refund_executions WHERE execution_id=?",
            (row["execution_id"],)
        ).fetchone()
        return {"ok": True, "changed": True, "execution": self._row(updated)}

    def transition(self, execution_id, target, actor_id, channel_request_id=None,
                   result_snapshot=None, note=""):
        target = str(target or "").strip().upper()
        if not str(actor_id or "").strip():
            return {"ok": False, "error": "actor_required"}
        if target not in EXECUTION_STATUSES:
            return {"ok": False, "error": "invalid_execution_status"}
        allowed = {
            "NOT_SUBMITTED": {"SUBMITTING", "CANCELLED"},
            "SUBMITTING": {"SUBMITTED", "PROCESSING", "UNKNOWN", "FAILED"},
            "SUBMITTED": {"PROCESSING", "SUCCEEDED", "FAILED", "UNKNOWN"},
            "PROCESSING": {"SUCCEEDED", "FAILED", "UNKNOWN"},
            "UNKNOWN": {"SUBMITTED", "PROCESSING", "SUCCEEDED", "FAILED"},
            "FAILED": set(), "SUCCEEDED": set(), "CANCELLED": set(),
        }
        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM refund_executions WHERE execution_id=?",
                (str(execution_id),)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "execution_not_found"}
            current = row["execution_status"]
            if target not in allowed.get(current, set()):
                return {"ok": False, "error": "invalid_execution_transition",
                        "current_status": current, "requested_status": target}
            if target == "SUBMITTING" and current != "NOT_SUBMITTED":
                return {"ok": False, "error": "execution_not_ready"}
            if target == "SUBMITTING":
                # This is only a simulated claim. No external payment call occurs.
                pass
            if target == "CANCELLED" and current != "NOT_SUBMITTED":
                return {"ok": False, "error": "execution_already_submitted_or_uncertain"}
            if target in {"SUBMITTED", "PROCESSING", "SUCCEEDED"} and current == "UNKNOWN":
                if not str(channel_request_id or row["channel_request_id"] or "").strip() and target != "SUCCEEDED":
                    return {"ok": False, "error": "channel_reconciliation_evidence_required"}
            if target == "SUCCEEDED":
                evidence = result_snapshot or {}
                if not isinstance(evidence, dict) or not str(
                    evidence.get("receipt_reference") or evidence.get("channel_transaction_id") or ""
                ).strip():
                    return {"ok": False, "error": "success_receipt_required"}
            if target == "FAILED":
                evidence = result_snapshot or {}
                if not isinstance(evidence, dict) or not str(
                    evidence.get("failure_code") or evidence.get("failure_reason") or ""
                ).strip():
                    return {"ok": False, "error": "explicit_failure_evidence_required"}
            if target == "SUBMITTED" and not str(channel_request_id or "").strip():
                return {"ok": False, "error": "channel_request_id_required"}
            return self._transition(
                conn, row, target, actor_id, "EXECUTION_" + target,
                {"note": str(note or "")}, now, channel_request_id, result_snapshot,
            )

    def list_by_case(self, refund_case_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_executions WHERE refund_case_id=? "
                "ORDER BY attempt_no", (str(refund_case_id),)
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_events(self, execution_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_execution_events WHERE execution_id=? "
                "ORDER BY sequence_no", (str(execution_id),)
            ).fetchall()
        return [dict(row) for row in rows]
