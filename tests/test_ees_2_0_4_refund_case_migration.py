import sqlite3

from scripts.migrate_refund_case_multi_application_2026_12 import migrate


def test_refund_case_migration_preserves_cases_events_and_allows_multiple_cases(tmp_path):
    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE tickets (ticket_id TEXT PRIMARY KEY);
        INSERT INTO tickets VALUES ('TKT-1');
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL,
            task_type TEXT NOT NULL
        );
        INSERT INTO tasks VALUES ('TSK-REFUND','TKT-1','REFUND_VERIFICATION');
        INSERT INTO tasks VALUES ('TSK-GENERIC','TKT-1','OTHER');
        CREATE TABLE refund_cases (
            refund_case_id TEXT PRIMARY KEY,
            ticket_id TEXT NOT NULL UNIQUE,
            booking_id TEXT NOT NULL,
            guest_id TEXT NOT NULL,
            refund_status TEXT NOT NULL,
            decision_json TEXT NOT NULL,
            booking_snapshot_json TEXT NOT NULL,
            policy_snapshot_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(ticket_id) REFERENCES tickets(ticket_id) ON DELETE RESTRICT
        );
        CREATE TABLE refund_events (
            sequence_no INTEGER NOT NULL,
            event_id TEXT PRIMARY KEY,
            refund_case_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(refund_case_id) REFERENCES refund_cases(refund_case_id) ON DELETE RESTRICT
        );
        INSERT INTO refund_cases VALUES (
            'RFC-1','TKT-1','BOOK-1','GUEST-1','REJECTED',
            '{"decision":"MANUAL_REVIEW"}','{}','{}','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z'
        );
        INSERT INTO refund_events VALUES (
            1,'RFE-1','RFC-1','REFUND_CASE_CREATED','system','{}','2026-12-01T00:00:00Z'
        );
    """)
    conn.commit()
    conn.close()

    backup = migrate(str(db))
    assert backup.is_file()

    conn = sqlite3.connect(db)
    conn.execute("PRAGMA foreign_keys=ON")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(refund_cases)")}
    assert {"application_no", "parent_refund_case_id", "idempotency_key"}.issubset(columns)
    assert conn.execute("SELECT COUNT(*) FROM refund_cases").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM refund_events").fetchone()[0] == 1
    assert conn.execute("SELECT application_no FROM refund_cases WHERE refund_case_id='RFC-1'").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    task_columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
    assert "refund_case_id" in task_columns
    assert conn.execute(
        "SELECT refund_case_id FROM tasks WHERE task_id='TSK-REFUND'"
    ).fetchone()[0] == "RFC-1"
    assert conn.execute(
        "SELECT refund_case_id FROM tasks WHERE task_id='TSK-GENERIC'"
    ).fetchone()[0] is None
    conn.execute("""
        INSERT INTO refund_cases (
            refund_case_id,ticket_id,booking_id,application_no,parent_refund_case_id,
            idempotency_key,guest_id,refund_status,decision_json,booking_snapshot_json,
            policy_snapshot_json,created_at,updated_at
        ) VALUES ('RFC-2','TKT-1','BOOK-1',2,'RFC-1','guest:operation-2',
                  'GUEST-1','PENDING_VERIFICATION','{}','{}','{}',
                  '2026-12-02T00:00:00Z','2026-12-02T00:00:00Z')
    """)
    assert conn.execute("SELECT COUNT(*) FROM refund_cases WHERE ticket_id='TKT-1'").fetchone()[0] == 2
    conn.close()
