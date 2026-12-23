"""SQLite persistence for RefundCase and append-only RefundEvent records."""
from __future__ import annotations
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class RefundCaseService:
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
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _init_db(self):
        with self._connection(write=True) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS refund_cases (
                refund_case_id TEXT PRIMARY KEY,
                ticket_id TEXT NOT NULL,
                booking_id TEXT NOT NULL,
                application_no INTEGER NOT NULL DEFAULT 1,
                parent_refund_case_id TEXT,
                idempotency_key TEXT NOT NULL UNIQUE,
                guest_id TEXT NOT NULL,
                refund_status TEXT NOT NULL,
                decision_json TEXT NOT NULL,
                booking_snapshot_json TEXT NOT NULL,
                policy_snapshot_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(ticket_id) REFERENCES tickets(ticket_id) ON DELETE RESTRICT,
                FOREIGN KEY(parent_refund_case_id) REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
            )""")
            required_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(refund_cases)").fetchall()
            }
            required_v2_columns = {"application_no", "parent_refund_case_id", "idempotency_key"}
            if not required_v2_columns.issubset(required_columns):
                raise RuntimeError(
                    "refund_cases_schema_v2_required: back up the database and run "
                    "python scripts/migrate_refund_case_multi_application_2026_12.py "
                    "--db data/tickets.sqlite3 before starting EES 2.0.4"
                )
            conn.execute("""CREATE INDEX IF NOT EXISTS idx_refund_cases_ticket_application
                ON refund_cases(ticket_id, application_no)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS refund_events (
                sequence_no INTEGER NOT NULL,
                event_id TEXT PRIMARY KEY,
                refund_case_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(refund_case_id) REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
            )""")
            conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_events_sequence
                ON refund_events(refund_case_id, sequence_no)""")
            conn.execute("""CREATE TRIGGER IF NOT EXISTS prevent_refund_event_update
                BEFORE UPDATE ON refund_events BEGIN
                SELECT RAISE(ABORT, 'refund_events_are_append_only'); END""")
            conn.execute("""CREATE TRIGGER IF NOT EXISTS prevent_refund_event_delete
                BEFORE DELETE ON refund_events BEGIN
                SELECT RAISE(ABORT, 'refund_events_are_append_only'); END""")

    @staticmethod
    def _row(row):
        if not row:
            return None
        item = dict(row)
        for key in ("decision_json", "booking_snapshot_json", "policy_snapshot_json"):
            item[key[:-5]] = json.loads(item.pop(key) or "{}")
        return item

    def create_case(self, ticket_id, booking_id, guest_id, decision,
                    booking_snapshot, policy_snapshot, actor_id="refund-workflow",
                    idempotency_key=None, parent_refund_case_id=None):
        now = self._now()
        key = str(idempotency_key or ("legacy:" + uuid.uuid4().hex))
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM refund_cases WHERE idempotency_key=?", (key,)
            ).fetchone()
            if existing:
                if existing["ticket_id"] != str(ticket_id):
                    return {"ok": False, "error": "refund_case_idempotency_conflict"}
                return {"ok": True, "created": False, "case": self._row(existing)}

            latest = conn.execute(
                "SELECT * FROM refund_cases WHERE ticket_id=? "
                "ORDER BY application_no DESC, created_at DESC LIMIT 1",
                (str(ticket_id),),
            ).fetchone()
            terminal_statuses = {"REJECTED", "REFUND_RECORDED"}
            if latest and latest["refund_status"] not in terminal_statuses:
                return {
                    "ok": False,
                    "error": "active_refund_case_exists",
                    "active_refund_case_id": latest["refund_case_id"],
                    "active_refund_status": latest["refund_status"],
                }

            if parent_refund_case_id is None and latest:
                parent_refund_case_id = latest["refund_case_id"]
            application_no = int(latest["application_no"]) + 1 if latest else 1
            case_id = "RFC-" + uuid.uuid4().hex[:10].upper()
            status = "POLICY_REVIEW_REQUIRED" if decision.get("decision") == "MANUAL_REVIEW" else "PENDING_VERIFICATION"
            conn.execute("""INSERT INTO refund_cases (
                refund_case_id,ticket_id,booking_id,guest_id,refund_status,decision_json,
                booking_snapshot_json,policy_snapshot_json,application_no,parent_refund_case_id,
                idempotency_key,created_at,updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                case_id, ticket_id, booking_id, guest_id, status,
                json.dumps(decision, ensure_ascii=False, sort_keys=True),
                json.dumps(booking_snapshot or {}, ensure_ascii=False, sort_keys=True),
                json.dumps(policy_snapshot or {}, ensure_ascii=False, sort_keys=True),
                application_no, parent_refund_case_id, key, now, now,
            ))
            self._append_event(conn, case_id, "REFUND_CASE_CREATED", actor_id, {
                "refund_status": status, "decision": decision,
                "application_no": application_no,
                "parent_refund_case_id": parent_refund_case_id,
            }, now)
            row = conn.execute("SELECT * FROM refund_cases WHERE refund_case_id=?", (case_id,)).fetchone()
            return {"ok": True, "created": True, "case": self._row(row)}

    def _append_event(self, conn, case_id, event_type, actor_id, payload, now):
        sequence = conn.execute(
            "SELECT COALESCE(MAX(sequence_no),0)+1 FROM refund_events WHERE refund_case_id=?",
            (case_id,),
        ).fetchone()[0]
        conn.execute("""INSERT INTO refund_events
            (sequence_no,event_id,refund_case_id,event_type,actor_id,payload_json,created_at)
            VALUES (?,?,?,?,?,?,?)""", (
            sequence, "RFE-" + uuid.uuid4().hex[:12].upper(), case_id,
            event_type, str(actor_id), json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), now,
        ))

    def get_case(self, refund_case_id):
        """Fetch one RefundCase by its stable identifier."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM refund_cases WHERE refund_case_id=?",
                (str(refund_case_id),),
            ).fetchone()
        return self._row(row)

    def get_by_ticket(self, ticket_id):
        """Backward-compatible latest-case lookup; use list_by_ticket for history."""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM refund_cases WHERE ticket_id=? "
                "ORDER BY application_no DESC, created_at DESC LIMIT 1",
                (ticket_id,),
            ).fetchone()
        return self._row(row)

    def list_by_ticket(self, ticket_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_cases WHERE ticket_id=? "
                "ORDER BY application_no ASC, created_at ASC",
                (ticket_id,),
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_events(self, refund_case_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_events WHERE refund_case_id=? ORDER BY sequence_no",
                (refund_case_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_status(self, refund_case_id, new_status, actor_id, note="", decision_patch=None):
        """Update case status and optional verified decision fields with an immutable event."""
        allowed = {
            "POLICY_REVIEW_REQUIRED": {
                "PENDING_VERIFICATION", "MANUAL_REVIEW", "REJECTED"
            },
            "PENDING_VERIFICATION": {
                "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION",
                "MANUAL_REVIEW", "REJECTED"
            },
            "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION": {
                "MANUAL_REVIEW", "REJECTED", "APPROVED_FOR_MANUAL_REFUND"
            },
            "APPROVED_FOR_MANUAL_REFUND": {"REFUND_RECORDED"},
            "MANUAL_REVIEW": {"PENDING_VERIFICATION", "REJECTED"},
            "REJECTED": set(),
            "REFUND_RECORDED": set(),
        }
        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM refund_cases WHERE refund_case_id=?",
                (str(refund_case_id),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "refund_case_not_found"}
            current = row["refund_status"]
            if new_status == current:
                return {"ok": True, "changed": False, "case": self._row(row)}
            if new_status not in allowed.get(current, set()):
                return {"ok": False, "error": "invalid_refund_case_transition",
                        "current_status": current}
            decision = json.loads(row["decision_json"] or "{}")
            if decision_patch is not None:
                if not isinstance(decision_patch, dict):
                    return {"ok": False, "error": "decision_patch_must_be_object"}
                decision.update(decision_patch)
            conn.execute(
                """UPDATE refund_cases
                   SET refund_status=?, decision_json=?, updated_at=?
                   WHERE refund_case_id=?""",
                (new_status, json.dumps(decision, ensure_ascii=False, sort_keys=True),
                 now, str(refund_case_id)),
            )
            self._append_event(conn, str(refund_case_id), "REFUND_CASE_STATUS_CHANGED",
                               actor_id, {"from_status": current, "to_status": new_status,
                                          "note": str(note or ""),
                                          "decision_patch": decision_patch or {}}, now)
            updated = conn.execute(
                "SELECT * FROM refund_cases WHERE refund_case_id=?",
                (str(refund_case_id),),
            ).fetchone()
            return {"ok": True, "changed": True, "case": self._row(updated)}

