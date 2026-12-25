"""Append-only negotiation history for declined human refund proposals.

This service records negotiation intent and references immutable Quote versions.
It does not calculate amounts, approve exceptions, or execute refunds.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


NEGOTIATION_STATUSES = {"OPEN", "AGREEMENT_REACHED", "CLOSED"}
RESPONSE_TYPES = {"REJECTED", "COUNTER_PROPOSED", "ACCEPTED"}


class RefundNegotiationService:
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
        return dict(row) if row else None

    def _init_db(self):
        with self._connection(write=True) as conn:
            for table in ("refund_cases", "refund_quotes"):
                if not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    raise RuntimeError(f"{table}_table_required_before_negotiation_service")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_negotiations (
                    negotiation_id TEXT PRIMARY KEY,
                    refund_case_id TEXT NOT NULL,
                    negotiation_no INTEGER NOT NULL,
                    negotiation_status TEXT NOT NULL,
                    opened_by TEXT NOT NULL,
                    opening_reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(refund_case_id, negotiation_no),
                    FOREIGN KEY(refund_case_id)
                        REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_negotiations_one_open
                ON refund_negotiations(refund_case_id)
                WHERE negotiation_status='OPEN'
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_negotiation_events (
                    sequence_no INTEGER NOT NULL,
                    event_id TEXT PRIMARY KEY,
                    negotiation_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    quote_id TEXT,
                    idempotency_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(negotiation_id, sequence_no),
                    UNIQUE(negotiation_id, idempotency_key),
                    FOREIGN KEY(negotiation_id)
                        REFERENCES refund_negotiations(negotiation_id) ON DELETE RESTRICT,
                    FOREIGN KEY(quote_id)
                        REFERENCES refund_quotes(quote_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_negotiation_event_update
                BEFORE UPDATE ON refund_negotiation_events BEGIN
                    SELECT RAISE(ABORT, 'refund_negotiation_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_negotiation_event_delete
                BEFORE DELETE ON refund_negotiation_events BEGIN
                    SELECT RAISE(ABORT, 'refund_negotiation_events_are_append_only');
                END
            """)

    def _append_event(self, conn, negotiation_id, event_type, actor_id,
                      quote_id, idempotency_key, payload, now):
        existing = conn.execute(
            "SELECT * FROM refund_negotiation_events "
            "WHERE negotiation_id=? AND idempotency_key=?",
            (negotiation_id, idempotency_key),
        ).fetchone()
        if existing:
            return existing
        sequence = conn.execute(
            "SELECT COALESCE(MAX(sequence_no),0)+1 "
            "FROM refund_negotiation_events WHERE negotiation_id=?",
            (negotiation_id,),
        ).fetchone()[0]
        event_id = "RNE-" + uuid.uuid4().hex[:12].upper()
        conn.execute("""
            INSERT INTO refund_negotiation_events
                (sequence_no,event_id,negotiation_id,event_type,actor_id,
                 quote_id,idempotency_key,payload_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (
            sequence, event_id, negotiation_id, event_type, str(actor_id),
            quote_id, idempotency_key,
            json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), now,
        ))
        return conn.execute(
            "SELECT * FROM refund_negotiation_events WHERE event_id=?", (event_id,)
        ).fetchone()

    def create_negotiation(self, refund_case_id, declined_quote_id,
                           actor_id, reason, idempotency_key):
        case_id = str(refund_case_id or "").strip()
        actor = str(actor_id or "").strip()
        reason = str(reason or "").strip()
        key = str(idempotency_key or "").strip()
        if not all((case_id, actor, reason, key, str(declined_quote_id or "").strip())):
            return {"ok": False, "error": "case_quote_actor_reason_and_idempotency_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            quote = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?",
                (str(declined_quote_id),),
            ).fetchone()
            if quote is None or quote["refund_case_id"] != case_id:
                return {"ok": False, "error": "declined_quote_not_found_for_case"}
            if quote["quote_status"] != "DECLINED":
                return {"ok": False, "error": "negotiation_requires_declined_quote",
                        "quote_status": quote["quote_status"]}
            existing = conn.execute(
                "SELECT * FROM refund_negotiation_events WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if existing:
                negotiation = conn.execute(
                    "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                    (existing["negotiation_id"],),
                ).fetchone()
                return {"ok": True, "created": False,
                        "negotiation": self._row(negotiation)}
            active = conn.execute(
                "SELECT * FROM refund_negotiations WHERE refund_case_id=? "
                "AND negotiation_status='OPEN'", (case_id,),
            ).fetchone()
            if active:
                return {"ok": False, "error": "active_negotiation_exists",
                        "negotiation_id": active["negotiation_id"]}
            latest = conn.execute(
                "SELECT COALESCE(MAX(negotiation_no),0) FROM refund_negotiations "
                "WHERE refund_case_id=?", (case_id,),
            ).fetchone()[0]
            negotiation_id = "RNG-" + uuid.uuid4().hex[:12].upper()
            conn.execute("""
                INSERT INTO refund_negotiations (
                    negotiation_id,refund_case_id,negotiation_no,negotiation_status,
                    opened_by,opening_reason,created_at,updated_at
                ) VALUES (?,?,?,'OPEN',?,?,?,?)
            """, (negotiation_id, case_id, int(latest)+1, actor, reason, now, now))
            self._append_event(
                conn, negotiation_id, "NEGOTIATION_OPENED", actor,
                str(declined_quote_id), key,
                {"reason": reason, "declined_quote_id": str(declined_quote_id)}, now,
            )
            row = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (negotiation_id,),
            ).fetchone()
            return {"ok": True, "created": True, "negotiation": self._row(row)}

    def record_offer(self, negotiation_id, quote_id, actor_id, summary,
                     idempotency_key):
        actor = str(actor_id or "").strip()
        summary = str(summary or "").strip()
        key = str(idempotency_key or "").strip()
        if not all((actor, summary, key, str(quote_id or "").strip())):
            return {"ok": False, "error": "offer_actor_summary_quote_and_idempotency_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            negotiation = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (str(negotiation_id),),
            ).fetchone()
            if negotiation is None:
                return {"ok": False, "error": "negotiation_not_found"}
            if negotiation["negotiation_status"] != "OPEN":
                return {"ok": False, "error": "negotiation_not_open"}
            replay = conn.execute(
                "SELECT * FROM refund_negotiation_events WHERE negotiation_id=? "
                "AND idempotency_key=?", (str(negotiation_id), key),
            ).fetchone()
            if replay:
                return {"ok": True, "created": False, "event": dict(replay)}
            quote = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (str(quote_id),)
            ).fetchone()
            if quote is None or quote["refund_case_id"] != negotiation["refund_case_id"]:
                return {"ok": False, "error": "offer_quote_not_found_for_case"}
            if quote["quote_status"] != "PRESENTED":
                return {"ok": False, "error": "offer_quote_must_be_presented",
                        "quote_status": quote["quote_status"]}
            previous = conn.execute("""
                SELECT q.quote_version FROM refund_negotiation_events e
                JOIN refund_quotes q ON q.quote_id=e.quote_id
                WHERE e.negotiation_id=? AND e.event_type='STAFF_OFFER'
                ORDER BY e.sequence_no DESC LIMIT 1
            """, (str(negotiation_id),)).fetchone()
            if previous and int(quote["quote_version"]) <= int(previous["quote_version"]):
                return {"ok": False, "error": "new_quote_version_required_for_next_offer"}
            event = self._append_event(
                conn, str(negotiation_id), "STAFF_OFFER", actor, str(quote_id),
                key, {"summary": summary, "quote_version": quote["quote_version"],
                      "amount_cents": quote["amount_cents"], "currency": quote["currency"]},
                now,
            )
            conn.execute(
                "UPDATE refund_negotiations SET updated_at=? WHERE negotiation_id=?",
                (now, str(negotiation_id)),
            )
            return {"ok": True, "created": True, "event": dict(event)}

    def record_response(self, negotiation_id, response_type, actor_id, message,
                        idempotency_key, quote_id=None):
        response = str(response_type or "").strip().upper()
        actor = str(actor_id or "").strip()
        message = str(message or "").strip()
        key = str(idempotency_key or "").strip()
        if response not in RESPONSE_TYPES:
            return {"ok": False, "error": "invalid_negotiation_response"}
        if not all((actor, message, key)):
            return {"ok": False, "error": "response_actor_message_and_idempotency_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            negotiation = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (str(negotiation_id),),
            ).fetchone()
            if negotiation is None:
                return {"ok": False, "error": "negotiation_not_found"}
            if negotiation["negotiation_status"] != "OPEN":
                return {"ok": False, "error": "negotiation_not_open"}
            replay = conn.execute(
                "SELECT * FROM refund_negotiation_events WHERE negotiation_id=? "
                "AND idempotency_key=?", (str(negotiation_id), key),
            ).fetchone()
            if replay:
                return {"ok": True, "created": False, "event": dict(replay)}
            latest_offer = conn.execute("""
                SELECT e.quote_id,q.quote_status FROM refund_negotiation_events e
                LEFT JOIN refund_quotes q ON q.quote_id=e.quote_id
                WHERE e.negotiation_id=? AND e.event_type='STAFF_OFFER'
                ORDER BY e.sequence_no DESC LIMIT 1
            """, (str(negotiation_id),)).fetchone()
            if response == "ACCEPTED":
                if not latest_offer or not quote_id or latest_offer["quote_id"] != str(quote_id):
                    return {"ok": False, "error": "acceptance_must_reference_latest_offer"}
                if latest_offer["quote_status"] != "ACCEPTED":
                    return {"ok": False, "error": "quote_service_acceptance_required"}
            if response != "ACCEPTED" and quote_id is not None:
                return {"ok": False, "error": "quote_id_only_valid_for_acceptance"}
            event = self._append_event(
                conn, str(negotiation_id), "USER_" + response, actor,
                str(quote_id) if quote_id else None, key, {"message": message}, now,
            )
            target = "AGREEMENT_REACHED" if response == "ACCEPTED" else "OPEN"
            conn.execute(
                "UPDATE refund_negotiations SET negotiation_status=?,updated_at=? "
                "WHERE negotiation_id=?", (target, now, str(negotiation_id)),
            )
            return {"ok": True, "created": True, "event": dict(event),
                    "negotiation_status": target}

    def close_negotiation(self, negotiation_id, actor_id, reason, idempotency_key):
        actor = str(actor_id or "").strip()
        reason = str(reason or "").strip()
        key = str(idempotency_key or "").strip()
        if not all((actor, reason, key)):
            return {"ok": False, "error": "actor_reason_and_idempotency_required"}
        now = self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (str(negotiation_id),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "negotiation_not_found"}
            if row["negotiation_status"] != "OPEN":
                return {"ok": False, "error": "negotiation_not_open"}
            self._append_event(
                conn, str(negotiation_id), "NEGOTIATION_CLOSED", actor,
                None, key, {"reason": reason}, now,
            )
            conn.execute(
                "UPDATE refund_negotiations SET negotiation_status='CLOSED',updated_at=? "
                "WHERE negotiation_id=?", (now, str(negotiation_id)),
            )
            updated = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (str(negotiation_id),),
            ).fetchone()
            return {"ok": True, "changed": True, "negotiation": self._row(updated)}

    def get(self, negotiation_id):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM refund_negotiations WHERE negotiation_id=?",
                (str(negotiation_id),),
            ).fetchone()
        return self._row(row)

    def list_by_case(self, refund_case_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_negotiations WHERE refund_case_id=? "
                "ORDER BY negotiation_no", (str(refund_case_id),),
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_events(self, negotiation_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_negotiation_events WHERE negotiation_id=? "
                "ORDER BY sequence_no", (str(negotiation_id),),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            result.append(item)
        return result
