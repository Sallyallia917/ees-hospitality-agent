"""Safely migrate RefundCase from one case per Ticket to multiple applications.

The migration creates a timestamped SQLite backup, rebuilds only refund_cases,
preserves all RefundCase and RefundEvent rows, and validates foreign keys.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def migrate(db_path: str) -> Path:
    database = Path(db_path).expanduser().resolve()
    if not database.is_file():
        raise FileNotFoundError(f"Database does not exist: {database}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = database.with_name(f"{database.name}.before-refund-case-multi-{stamp}.bak")
    with sqlite3.connect(database, timeout=30) as source, sqlite3.connect(backup) as target:
        source.backup(target)

    conn = sqlite3.connect(database, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        # Must be disabled before BEGIN so the parent table can be rebuilt while
        # refund_events keeps its FK declaration targeting the final table name.
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        tables = {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "refund_cases" not in tables or "refund_events" not in tables:
            raise RuntimeError("refund_cases/refund_events tables are required")

        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(refund_cases)")
        }
        if {"application_no", "parent_refund_case_id", "idempotency_key"}.issubset(columns):
            conn.rollback()
            return backup

        required = {
            "refund_case_id", "ticket_id", "booking_id", "guest_id",
            "refund_status", "decision_json", "booking_snapshot_json",
            "policy_snapshot_json", "created_at", "updated_at",
        }
        if not required.issubset(columns):
            raise RuntimeError(
                f"Unexpected legacy refund_cases schema; missing {sorted(required - columns)}"
            )

        old_count = conn.execute("SELECT COUNT(*) FROM refund_cases").fetchone()[0]
        event_count = conn.execute("SELECT COUNT(*) FROM refund_events").fetchone()[0]
        duplicate_keys = conn.execute("""
            SELECT ticket_id, COUNT(*) AS total FROM refund_cases
            GROUP BY ticket_id HAVING COUNT(*) > 1
        """).fetchall()
        if duplicate_keys:
            raise RuntimeError(
                "Legacy table unexpectedly contains duplicate Ticket links; refusing automatic migration"
            )

        conn.execute("""
            CREATE TABLE refund_cases_v2 (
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
                FOREIGN KEY(parent_refund_case_id) REFERENCES refund_cases_v2(refund_case_id) ON DELETE RESTRICT
            )
        """)
        conn.execute("""
            INSERT INTO refund_cases_v2 (
                refund_case_id, ticket_id, booking_id, application_no,
                parent_refund_case_id, idempotency_key, guest_id, refund_status,
                decision_json, booking_snapshot_json, policy_snapshot_json,
                created_at, updated_at
            )
            SELECT refund_case_id, ticket_id, booking_id, 1, NULL,
                   'legacy:' || refund_case_id, guest_id, refund_status,
                   decision_json, booking_snapshot_json, policy_snapshot_json,
                   created_at, updated_at
            FROM refund_cases
        """)
        conn.execute("DROP TABLE refund_cases")
        conn.execute("ALTER TABLE refund_cases_v2 RENAME TO refund_cases")
        conn.execute("""
            CREATE INDEX idx_refund_cases_ticket_application
            ON refund_cases(ticket_id, application_no)
        """)

        # Add the nullable Task -> RefundCase association when the Task table
        # exists. Backfill only unambiguous legacy refund tasks: exactly one
        # RefundCase for the Ticket. Never guess when multiple cases exist.
        task_table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        linked_task_count = 0
        if task_table_exists:
            task_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)")
            }
            if "refund_case_id" not in task_columns:
                conn.execute("ALTER TABLE tasks ADD COLUMN refund_case_id TEXT")
            conn.execute("""
                UPDATE tasks
                SET refund_case_id = (
                    SELECT MIN(rc.refund_case_id)
                    FROM refund_cases AS rc
                    WHERE rc.ticket_id = tasks.ticket_id
                )
                WHERE refund_case_id IS NULL
                  AND task_type IN ('REFUND_POLICY_REVIEW', 'REFUND_VERIFICATION')
                  AND (
                    SELECT COUNT(*) FROM refund_cases AS rc
                    WHERE rc.ticket_id = tasks.ticket_id
                  ) = 1
            """)
            linked_task_count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE refund_case_id IS NOT NULL"
            ).fetchone()[0]
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_refund_case
                ON tasks(refund_case_id)
            """)

        new_count = conn.execute("SELECT COUNT(*) FROM refund_cases").fetchone()[0]
        new_event_count = conn.execute("SELECT COUNT(*) FROM refund_events").fetchone()[0]
        if new_count != old_count or new_event_count != event_count:
            raise RuntimeError("Row-count verification failed; migration rolled back")
        fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise RuntimeError(f"Foreign-key verification failed: {[tuple(r) for r in fk_errors]}")

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return backup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/tickets.sqlite3")
    args = parser.parse_args()
    backup = migrate(args.db)
    print("RefundCase multi-application migration completed.")
    print(f"Backup: {backup}")
    print("Existing RefundCase and RefundEvent rows were preserved.")
    print("Existing cases were assigned application_no=1 and legacy idempotency keys.")
    print("Unambiguous legacy refund Tasks were linked to their sole RefundCase.")
    print("No historical Quote, Appeal or payment execution records were fabricated.")


if __name__ == "__main__":
    main()
