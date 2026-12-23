"""Immutable refund quote versions and append-only user decision history."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


QUOTE_STATUSES = {"PRESENTED", "ACCEPTED", "DECLINED", "EXPIRED", "SUPERSEDED"}


class QuoteService:
    """Persist versioned quotes; quote acceptance is not payment execution."""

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
    def _parse_time(value):
        if not value:
            raise ValueError("expires_at_required")
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("expires_at_invalid") from exc
        if parsed.tzinfo is None:
            raise ValueError("expires_at_timezone_required")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _row(row):
        if row is None:
            return None
        item = dict(row)
        item["terms"] = json.loads(item.pop("terms_json") or "{}")
        item["calculation_snapshot"] = json.loads(
            item.pop("calculation_snapshot_json") or "{}"
        )
        return item

    def _init_db(self):
        with self._connection(write=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='refund_cases'"
            ).fetchone():
                raise RuntimeError("refund_cases_table_required_before_quote_service")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_quotes (
                    quote_id TEXT PRIMARY KEY,
                    refund_case_id TEXT NOT NULL,
                    quote_version INTEGER NOT NULL,
                    quote_status TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
                    penalty_amount_cents INTEGER NOT NULL DEFAULT 0
                        CHECK(penalty_amount_cents >= 0),
                    currency TEXT NOT NULL CHECK(length(currency) = 3),
                    terms_json TEXT NOT NULL DEFAULT '{}',
                    calculation_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    policy_snapshot_id TEXT,
                    rule_version TEXT,
                    change_reason TEXT,
                    expires_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(refund_case_id, quote_version),
                    FOREIGN KEY(refund_case_id)
                        REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_refund_quotes_case_version
                ON refund_quotes(refund_case_id, quote_version)
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS refund_quote_events (
                    sequence_no INTEGER NOT NULL,
                    event_id TEXT PRIMARY KEY,
                    quote_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(quote_id) REFERENCES refund_quotes(quote_id)
                        ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_quote_events_sequence
                ON refund_quote_events(quote_id, sequence_no)
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_quote_event_update
                BEFORE UPDATE ON refund_quote_events BEGIN
                    SELECT RAISE(ABORT, 'refund_quote_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_quote_event_delete
                BEFORE DELETE ON refund_quote_events BEGIN
                    SELECT RAISE(ABORT, 'refund_quote_events_are_append_only');
                END
            """)
            conn.execute("""
                CREATE TRIGGER IF NOT EXISTS prevent_refund_quote_terms_rewrite
                BEFORE UPDATE OF refund_case_id, quote_version, amount_cents,
                    penalty_amount_cents, currency, terms_json,
                    calculation_snapshot_json, policy_snapshot_id, rule_version,
                    change_reason, expires_at, created_by, created_at
                ON refund_quotes BEGIN
                    SELECT RAISE(ABORT, 'refund_quote_terms_are_immutable');
                END
            """)

    def _append_event(self, conn, quote_id, event_type, actor_id, payload, now):
        sequence = conn.execute(
            "SELECT COALESCE(MAX(sequence_no), 0) + 1 "
            "FROM refund_quote_events WHERE quote_id=?", (quote_id,)
        ).fetchone()[0]
        conn.execute("""
            INSERT INTO refund_quote_events
                (sequence_no, event_id, quote_id, event_type, actor_id,
                 payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            sequence, "RQE-" + uuid.uuid4().hex[:12].upper(), quote_id,
            event_type, str(actor_id),
            json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            now.isoformat(timespec="seconds"),
        ))

    def create_quote(
        self, refund_case_id, amount_cents, currency, expires_at,
        actor_id, penalty_amount_cents=0, terms=None,
        calculation_snapshot=None, policy_snapshot_id=None, rule_version=None,
        change_reason=None,
    ):
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents < 0:
            return {"ok": False, "error": "amount_cents_must_be_nonnegative_integer"}
        if (isinstance(penalty_amount_cents, bool)
                or not isinstance(penalty_amount_cents, int)
                or penalty_amount_cents < 0):
            return {"ok": False, "error": "penalty_amount_cents_must_be_nonnegative_integer"}
        currency = str(currency or "").strip().upper()
        if len(currency) != 3 or not currency.isalpha():
            return {"ok": False, "error": "currency_must_be_three_letter_code"}
        if not str(actor_id or "").strip():
            return {"ok": False, "error": "actor_required"}
        try:
            expiry = self._parse_time(expires_at)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        now = self._now()
        if expiry <= now:
            return {"ok": False, "error": "quote_expiry_must_be_future"}
        case_id = str(refund_case_id or "").strip()
        with self._connection(write=True) as conn:
            case = conn.execute(
                "SELECT refund_case_id FROM refund_cases WHERE refund_case_id=?",
                (case_id,),
            ).fetchone()
            if case is None:
                return {"ok": False, "error": "refund_case_not_found"}
            previous = conn.execute(
                "SELECT * FROM refund_quotes WHERE refund_case_id=? "
                "ORDER BY quote_version DESC LIMIT 1", (case_id,)
            ).fetchone()
            version = int(previous["quote_version"]) + 1 if previous else 1
            if previous and not str(change_reason or "").strip():
                return {"ok": False, "error": "quote_change_reason_required"}
            # Creating a new version is an explicit business action. It revokes
            # the prior quote's authority without rewriting its financial terms.
            if previous and previous["quote_status"] in {"PRESENTED", "ACCEPTED"}:
                conn.execute(
                    "UPDATE refund_quotes SET quote_status='SUPERSEDED', updated_at=? "
                    "WHERE quote_id=?",
                    (now.isoformat(timespec="seconds"), previous["quote_id"]),
                )
                self._append_event(
                    conn, previous["quote_id"], "QUOTE_SUPERSEDED", actor_id,
                    {"superseded_by_version": version,
                     "change_reason": str(change_reason)}, now,
                )
            quote_id = "RQT-" + uuid.uuid4().hex[:12].upper()
            timestamp = now.isoformat(timespec="seconds")
            conn.execute("""
                INSERT INTO refund_quotes (
                    quote_id, refund_case_id, quote_version, quote_status,
                    amount_cents, penalty_amount_cents, currency, terms_json,
                    calculation_snapshot_json, policy_snapshot_id, rule_version,
                    change_reason, expires_at, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, 'PRESENTED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                quote_id, case_id, version, amount_cents, penalty_amount_cents,
                currency, json.dumps(terms or {}, ensure_ascii=False, sort_keys=True),
                json.dumps(calculation_snapshot or {}, ensure_ascii=False, sort_keys=True),
                policy_snapshot_id, rule_version, change_reason,
                expiry.isoformat(timespec="seconds"), str(actor_id), timestamp, timestamp,
            ))
            self._append_event(conn, quote_id, "QUOTE_PRESENTED", actor_id, {
                "quote_version": version, "amount_cents": amount_cents,
                "penalty_amount_cents": penalty_amount_cents,
                "currency": currency, "expires_at": expiry.isoformat(),
                "policy_snapshot_id": policy_snapshot_id,
                "rule_version": rule_version, "change_reason": change_reason,
            }, now)
            row = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (quote_id,)
            ).fetchone()
            return {"ok": True, "created": True, "quote": self._row(row)}

    def get_quote(self, quote_id):
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (str(quote_id),)
            ).fetchone()
        return self._row(row)

    def list_by_case(self, refund_case_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_quotes WHERE refund_case_id=? "
                "ORDER BY quote_version", (str(refund_case_id),)
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_events(self, quote_id):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM refund_quote_events WHERE quote_id=? "
                "ORDER BY sequence_no", (str(quote_id),)
            ).fetchall()
        return [dict(row) for row in rows]

    def _expire_if_due(self, conn, row, actor_id, now):
        expiry = self._parse_time(row["expires_at"])
        if row["quote_status"] == "PRESENTED" and now >= expiry:
            timestamp = now.isoformat(timespec="seconds")
            conn.execute(
                "UPDATE refund_quotes SET quote_status='EXPIRED', updated_at=? "
                "WHERE quote_id=?",
                (timestamp, row["quote_id"]),
            )
            self._append_event(conn, row["quote_id"], "QUOTE_EXPIRED", actor_id,
                               {"expired_at": timestamp}, now)
            return True
        return False

    def record_user_decision(self, quote_id, decision, actor_id, occurred_at=None):
        decision = str(decision or "").strip().upper()
        target = {"ACCEPT": "ACCEPTED", "DECLINE": "DECLINED"}.get(decision)
        if target is None:
            return {"ok": False, "error": "invalid_quote_decision"}
        if not str(actor_id or "").strip():
            return {"ok": False, "error": "actor_required"}
        now = self._parse_time(occurred_at) if occurred_at else self._now()
        with self._connection(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (str(quote_id),)
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "quote_not_found"}
            if self._expire_if_due(conn, row, actor_id, now):
                return {"ok": False, "error": "quote_expired"}
            if row["quote_status"] != "PRESENTED":
                return {"ok": False, "error": "quote_not_decisionable",
                        "quote_status": row["quote_status"]}
            timestamp = now.isoformat(timespec="seconds")
            conn.execute(
                "UPDATE refund_quotes SET quote_status=?, updated_at=? WHERE quote_id=?",
                (target, timestamp, str(quote_id)),
            )
            self._append_event(conn, str(quote_id), "QUOTE_" + target, actor_id, {
                "decision": target, "occurred_at": timestamp,
            }, now)
            updated = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_id=?", (str(quote_id),)
            ).fetchone()
            return {"ok": True, "changed": True, "quote": self._row(updated)}

    def expire_due_quotes(self, actor_id="system", now=None):
        instant = self._parse_time(now) if now else self._now()
        expired = []
        with self._connection(write=True) as conn:
            rows = conn.execute(
                "SELECT * FROM refund_quotes WHERE quote_status='PRESENTED'"
            ).fetchall()
            for row in rows:
                if self._expire_if_due(conn, row, actor_id, instant):
                    expired.append(row["quote_id"])
        return {"ok": True, "expired_quote_ids": expired, "count": len(expired)}
