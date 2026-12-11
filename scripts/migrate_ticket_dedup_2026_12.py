"""Safely mark the confirmed legacy duplicate tickets as canonical-linked records.

This migration never deletes or rewrites Ticket, Task, or Task Event history.
It creates a timestamped SQLite backup before making any schema/data changes.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

CANONICAL_TICKET_ID = "TKT-7E13168BCA"
DUPLICATE_TICKET_IDS = ("TKT-208DD3B9C8", "TKT-DF85E5E17A")
EXPECTED_BOOKING_ID = "DEMO-BOOKING-1003"
EXPECTED_ISSUE_TYPE = "ROOM_MAINTENANCE"


def migrate(db_path: str) -> Path:
    database = Path(db_path).expanduser().resolve()
    if not database.is_file():
        raise FileNotFoundError(f"Database does not exist: {database}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = database.with_name(f"{database.name}.before-dedup-{stamp}.bak")
    source = sqlite3.connect(database, timeout=30)
    try:
        destination = sqlite3.connect(backup)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()

    try:
        conn = sqlite3.connect(database, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(tickets)")}
            if "duplicate_of_ticket_id" not in columns:
                conn.execute(
                    "ALTER TABLE tickets ADD COLUMN duplicate_of_ticket_id TEXT "
                    "REFERENCES tickets(ticket_id) ON DELETE RESTRICT"
                )

            ids = (CANONICAL_TICKET_ID, *DUPLICATE_TICKET_IDS)
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT ticket_id, booking_id, issue_type, status, duplicate_of_ticket_id "
                f"FROM tickets WHERE ticket_id IN ({placeholders})",
                ids,
            ).fetchall()
            by_id = {row["ticket_id"]: row for row in rows}
            if set(by_id) != set(ids):
                raise RuntimeError("Expected migration tickets are missing; no records changed")
            expected_statuses = {
                CANONICAL_TICKET_ID: "RESOLVED",
                "TKT-208DD3B9C8": "RESOLVED",
                "TKT-DF85E5E17A": "SUBMITTED",
            }
            for ticket_id in ids:
                row = by_id[ticket_id]
                if row["status"] != expected_statuses[ticket_id]:
                    raise RuntimeError(
                        f"Unexpected status for {ticket_id}: {row['status']}; "
                        "refusing migration"
                    )
                if (row["booking_id"], row["issue_type"]) != (
                    EXPECTED_BOOKING_ID, EXPECTED_ISSUE_TYPE
                ):
                    raise RuntimeError(
                        f"Unexpected booking/issue pair for {ticket_id}; refusing migration"
                    )
                if row["duplicate_of_ticket_id"] not in (
                    None, CANONICAL_TICKET_ID
                ):
                    raise RuntimeError(
                        f"{ticket_id} is already linked to another canonical ticket"
                    )

            required_tables = {
                row["name"] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if not {"tasks", "task_events"}.issubset(required_tables):
                raise RuntimeError(
                    "tasks/task_events tables are missing; refusing partial migration"
                )

            expected_task_states = {
                "TSK-839D1D9DC5": ("TKT-7E13168BCA", "COMPLETED"),
                "TSK-65F910FF22": ("TKT-208DD3B9C8", "COMPLETED"),
                "TSK-9C4F47136D": ("TKT-DF85E5E17A", ("OPEN", "CANCELLED")),
            }
            task_rows = {}
            for task_id, (expected_ticket, expected_statuses) in expected_task_states.items():
                if isinstance(expected_statuses, str):
                    expected_statuses = (expected_statuses,)
                task = conn.execute(
                    "SELECT ticket_id, status FROM tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if (
                    task is None
                    or task["ticket_id"] != expected_ticket
                    or task["status"] not in expected_statuses
                ):
                    raise RuntimeError(
                        f"Unexpected or missing Task {task_id}; refusing migration"
                    )
                task_rows[task_id] = task

            # The open Task belongs to a duplicate submission. Preserve its row
            # and prior events, but cancel it with a new append-only audit event
            # so it cannot remain actionable after the Ticket is archived.
            open_duplicate_task = "TSK-9C4F47136D"
            if task_rows[open_duplicate_task]["status"] == "OPEN":
                now = datetime.now(timezone.utc).isoformat()
                conn.execute(
                    "UPDATE tasks SET status='CANCELLED', "
                    "result_summary=?, updated_at=? WHERE task_id=?",
                    (
                        "因重复工单归并而取消，未执行；原工单记录保留",
                        now,
                        open_duplicate_task,
                    ),
                )
                sequence_no = conn.execute(
                    "SELECT COALESCE(MAX(sequence_no), 0) + 1 "
                    "FROM task_events WHERE task_id=?",
                    (open_duplicate_task,),
                ).fetchone()[0]
                conn.execute("""
                    INSERT INTO task_events (
                        sequence_no, event_id, task_id, event_type,
                        from_status, to_status, actor_id, actor_role,
                        payload_json, created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (
                    sequence_no,
                    "TEV-" + uuid.uuid4().hex[:12].upper(),
                    open_duplicate_task,
                    "TASK_CANCELLED_DUPLICATE_TICKET",
                    "OPEN",
                    "CANCELLED",
                    "migration:ticket-dedup-2026-12",
                    "SYSTEM",
                    json.dumps({
                        "reason": "duplicate_ticket_submission",
                        "canonical_ticket_id": CANONICAL_TICKET_ID,
                        "note": "重复工单归并，任务未执行",
                    }, ensure_ascii=False),
                    now,
                ))

            for duplicate_id in DUPLICATE_TICKET_IDS:
                conn.execute(
                    "UPDATE tickets SET duplicate_of_ticket_id=? WHERE ticket_id=?",
                    (CANONICAL_TICKET_ID, duplicate_id),
                )

            conflicts = conn.execute("""
                SELECT booking_id, issue_type, COUNT(*) AS total
                FROM tickets
                WHERE booking_id IS NOT NULL AND TRIM(booking_id) <> ''
                  AND issue_type IS NOT NULL
                  AND duplicate_of_ticket_id IS NULL
                GROUP BY booking_id, issue_type
                HAVING COUNT(*) > 1
            """).fetchall()
            if conflicts:
                raise RuntimeError(
                    "Other canonical duplicates remain; refusing to create permanent "
                    f"uniqueness index: {[dict(row) for row in conflicts]}"
                )

            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_canonical_ticket_booking_issue
                ON tickets (booking_id, issue_type)
                WHERE booking_id IS NOT NULL
                  AND TRIM(booking_id) <> ''
                  AND issue_type IS NOT NULL
                  AND duplicate_of_ticket_id IS NULL
            """)
            conn.execute("DROP INDEX IF EXISTS uq_active_ticket_booking_issue")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception:
        # Keep the backup for inspection/recovery; never silently discard it.
        raise

    return backup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default="data/tickets.sqlite3",
        help="Path to the EES SQLite database (default: data/tickets.sqlite3)",
    )
    args = parser.parse_args()
    backup = migrate(args.db)
    print("Migration completed.")
    print(f"Backup: {backup}")
    print(f"Canonical ticket: {CANONICAL_TICKET_ID}")
    print("Duplicates: " + ", ".join(DUPLICATE_TICKET_IDS))
    print("All Ticket, Task and prior Task Event rows were preserved.")
    print("The unstarted duplicate Task was cancelled with an appended audit event.")


if __name__ == "__main__":
    main()
