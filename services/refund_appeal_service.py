"""Append-only refund appeal records with evidence-based repeat submissions."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone


APPEAL_STATUSES = {"SUBMITTED", "UNDER_REVIEW", "APPROVED", "REJECTED", "WITHDRAWN"}


class RefundAppealService:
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

    @staticmethod
    def _row(row):
        if row is None:
            return None
        item = dict(row)
        item["evidence"] = json.loads(item.pop("evidence_json") or "[]")
        item["facts"] = json.loads(item.pop("facts_json") or "{}")
        return item

    def _init_db(self):
        with self._connection(write=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='refund_cases'"
            ).fetchone():
                raise RuntimeError("refund_cases_table_required_before_appeal_service")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_appeals (
                    appeal_id TEXT PRIMARY KEY,
                    refund_case_id TEXT NOT NULL,
                    appeal_no INTEGER NOT NULL,
                    appeal_status TEXT NOT NULL,
                    appellant_id TEXT NOT NULL,
                    appeal_reason TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    facts_json TEXT NOT NULL DEFAULT '{}',
                    evidence_fingerprint TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    reviewer_id TEXT,
                    review_decision TEXT,
                    review_note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(refund_case_id, appeal_no),
                    FOREIGN KEY(refund_case_id)
                        REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_refund_appeals_case_no
                ON refund_appeals(refund_case_id, appeal_no)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_appeal_events (
                    sequence_no INTEGER NOT NULL,
                    event_id TEXT PRIMARY KEY,
                    appeal_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(appeal_id)
                        REFERENCES refund_appeals(appeal_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_appeal_events_sequence
                ON refund_appeal_events(appeal_id, sequence_no)
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_appeal_event_update
                BEFORE UPDATE ON refund_appeal_events BEGIN
                    SELECT RAISE(ABORT, 'refund_appeal_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_appeal_event_delete
                BEFORE DELETE ON refund_appeal_events BEGIN
                    SELECT RAISE(ABORT, 'refund_appeal_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_appeal_submission_rewrite
                BEFORE UPDATE OF refund_case_id, appeal_no, appellant_id, appeal_reason,
                    evidence_json, facts_json, evidence_fingerprint, idempotency_key,
                    created_at
                ON refund_appeals BEGIN
                    SELECT RAISE(ABORT, 'refund_appeal_submission_is_immutable');
                END
            """)

    def _append_event(self, conn, appeal_id, event_type, actor_id, payload, now):
        seq = conn.execute(
            "SELECT COALESCE(MAX(sequence_no),0)+1 FROM refund_appeal_events WHERE appeal_id=?",
            (appeal_id,),
        ).fetchone()[0]
        conn.execute("""
            INSERT INTO refund_appeal_events
                (sequence_no,event_id,appeal_id,event_type,actor_id,payload_json,created_at)
            VALUES (?,?,?,?,?,?,?)
        """, (
            seq, "RAE-" + uuid.uuid4().hex[:12].upper(), appeal_id, event_type,
            str(actor_id), json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), now,
        ))

    @staticmethod
    def _fingerprint(evidence, facts):
        payload = json.dumps(
            {"evidence": evidence, "facts": facts},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def create_appeal(self, refund_case_id, appellant_id, reason, evidence,
                      facts=None, idempotency_key=None):
        appellant = str(appellant_id or "").strip()
        reason = str(reason or "").strip()
        key = str(idempotency_key or "").strip()
        if not appellant:
            return {"ok": False, "error": "appellant_required"}
        if not reason:
            return {"ok": False, "error": "appeal_reason_required"}
        if not key:
            return {"ok": False, "error": "idempotency_key_required"}
        if not isinstance(evidence, list) or not evidence:
            return {"ok": False, "error": "new_evidence_required"}
        if not all(isinstance(item, dict) and item for item in evidence):
            return {"ok": False, "error": "evidence_items_must_be_nonempty_objects"}
        facts = facts if isinstance(facts, dict) else {}
        fingerprint = self._fingerprint(evidence, facts)
        now = self._now()
        with self._connection(write=True) as conn:
            duplicate = conn.execute(
                "SELECT * FROM refund_appeals WHERE idempotency_key=?", (key,)
            ).fetchone()
            if duplicate:
                if duplicate["refund_case_id"] != str(refund_case_id):
                    return {"ok": False, "error": "appeal_idempotency_conflict"}
                return {"ok": True, "created": False, "appeal": self._row(duplicate)}
            case = conn.execute(
                "SELECT refund_status FROM refund_cases WHERE refund_case_id=?",
                (str(refund_case_id),),
            ).fetchone()
            if case is None:
                return {"ok": False, "error": "refund_case_not_found"}
            if case["refund_status"] != "REJECTED":
                return {"ok": False, "error": "appeal_requires_rejected_refund_case",
                        "refund_status": case["refund_status"]}
            prior = conn.execute(
                "SELECT appeal_id,evidence_fingerprint,appeal_status FROM refund_appeals "
                "WHERE refund_case_id=? ORDER BY appeal_no DESC",
                (str(refund_case_id),),
            ).fetchall()
            if prior and fingerprint in {row["evidence_fingerprint"] for row in prior}:
                return {"ok": False, "error": "new_evidence_or_facts_required"}
            if prior and prior[-1]["appeal_status"] in {"SUBMITTED", "UNDER_REVIEW"}:
                return {"ok": False, "error": "active_appeal_exists"}
            appeal_no = len(prior) + 1
            appeal_id = "RAP-" + uuid.uuid4().hex[:12].upper()
            conn.execute("""
                INSERT INTO refund_appeals (
                    appeal_id,refund_case_id,appeal_no,appeal_status,appellant_id,
                    appeal_reason,evidence_json,facts_json,evidence_fingerprint,
                    idempotency_key,created_at,updated_at
                ) VALUES (?,?,?,'SUBMITTED',?,?,?,?,?,?,?,?)
            """, (
                appeal_id, str(refund_case_id), appeal_no, appellant, reason,
                json.dumps(evidence, ensure_ascii=False, sort_keys=True),
                json.dumps(facts, ensure_ascii=False, sort_keys=True),
                fingerprint, key, now, now,
            ))
            self._append_event(conn, appeal_id, "APPEAL_SUBMITTED", appellant, {
                "appeal_no": appeal_no, "reason": reason,
                "evidence_count": len(evidence), "evidence_fingerprint": fingerprint,
            }, now)
            row = conn.execute(
                "SELECT * FROM refund_appeals WHERE appeal_id=?", (appeal_id,)
            ).fetchone()
            return {"ok": True, "created": True, "appeal": self._row(row)}

    def review_appeal(self, appeal_id, decision, reviewer_id, note="",
                      evidence_assessment=None):
        decision = str(decision or "").strip().upper()
        target = {"APPROVE": "APPROVED", "REJECT": "REJECTED"}.get(decision)
        reviewer = str(reviewer_id or "").strip()
        if target is None:
            return {"ok": False, "error": "invalid_appeal_decision"}
        if not reviewer:
            return {"ok": False, "error": "reviewer_required"}
        if not str(note or "").strip():
            return {"ok": False, "error": "review_note_required"}
        if not isinstance(evidence_assessment, list) or not evidence_assessment:
            return {"ok": False, "error": "evidence_assessment_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM refund_appeals WHERE appeal_id=?", (str(appeal_id),)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "appeal_not_found"}
            if row["appeal_status"] not in {"SUBMITTED", "UNDER_REVIEW"}:
                same_review = (
                    row["reviewer_id"] == reviewer
                    and row["review_decision"] == decision
                    and row["review_note"] == str(note)
                )
                if row["appeal_status"] == target and same_review:
                    return {"ok": True, "changed": False, "appeal": self._row(row)}
                return {"ok": False, "error": "appeal_not_reviewable",
                        "appeal_status": row["appeal_status"]}
            conn.execute("""
                UPDATE refund_appeals SET appeal_status=?, reviewer_id=?,
                    review_decision=?, review_note=?, updated_at=? WHERE appeal_id=?
            """, (target, reviewer, decision, str(note), now, str(appeal_id)))
            self._append_event(conn, str(appeal_id), "APPEAL_" + target, reviewer, {
                "decision": decision, "note": str(note),
                "evidence_assessment": evidence_assessment,
            }, now)
            updated = conn.execute(
                "SELECT * FROM refund_appeals WHERE appeal_id=?", (str(appeal_id),)
            ).fetchone()
            return {"ok": True, "changed": True, "appeal": self._row(updated)}

    def get_appeal(self, appeal_id):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM refund_appeals WHERE appeal_id=?",
                (str(appeal_id),),
            ).fetchone()
        return self._row(row)

    def list_by_case(self, refund_case_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_appeals WHERE refund_case_id=? ORDER BY appeal_no",
                (str(refund_case_id),),
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_events(self, appeal_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_appeal_events WHERE appeal_id=? ORDER BY sequence_no",
                (str(appeal_id),),
            ).fetchall()
        return [dict(row) for row in rows]
