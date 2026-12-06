"""Safely mark the confirmed legacy duplicate tickets as canonical-linked records.

This migration never deletes or rewrites Ticket, Task, or Task Event history.
It creates a timestamped SQLite backup before making any schema/data changes.
"""
from __future__ import annotations

import argparse
import sqlite3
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

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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

            expected_task_states = {
                "TSK-839D1D9DC5": ("TKT-7E13168BCA", "COMPLETED"),
                "TSK-65F910FF22": ("TKT-208DD3B9C8", "COMPLETED"),
                "TSK-9C4F47136D": ("TKT-DF85E5E17A", "OPEN"),
            }
            for task_id, expected in expected_task_states.items():
                task = conn.execute(
                    "SELECT ticket_id, status FROM tasks WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                if task is None or (task["ticket_id"], task["status"]) != expected:
                    raise RuntimeError(
                        f"Unexpected or missing Task {task_id}; refusing migration"
                    )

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
    print("Ticket, Task and Task Event rows were not deleted.")


if __name__ == "__main__":
    main()
