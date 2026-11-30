import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from services.ticket_service import TicketService
from services.task_service import TaskService


@pytest.fixture
def services(tmp_path):
    db_path = tmp_path / "ees.sqlite3"
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)
    ticket = tickets.create_ticket(
        "guest-1", "空调不制冷", "MAINTENANCE",
        booking_id="BOOK-100", idempotency_key="ticket-request-1",
    )
    assert ticket["ok"] is True
    return tickets, tasks, ticket["ticket"]["ticket_id"]


def create_task(tasks, ticket_id, key="task-request-1"):
    return tasks.create_task(
        ticket_id=ticket_id,
        task_type="REPAIR",
        department="ENGINEERING",
        title="检查客房空调",
        description="检查空调无法制冷问题",
        priority="HIGH",
        idempotency_key=key,
        actor_id="frontdesk-1",
        actor_role="FRONT_DESK",
    )


def test_create_task_links_to_existing_ticket_and_records_event(services):
    _, tasks, ticket_id = services
    result = create_task(tasks, ticket_id)

    assert result["ok"] is True
    assert result["created"] is True
    task = result["task"]
    assert task["ticket_id"] == ticket_id
    assert task["status"] == "OPEN"
    assert task["department"] == "ENGINEERING"

    events = tasks.list_events(task["task_id"])
    assert len(events) == 1
    assert events[0]["event_type"] == "TASK_CREATED"
    assert events[0]["actor_id"] == "frontdesk-1"


def test_task_requires_existing_ticket(services):
    _, tasks, _ = services
    result = tasks.create_task(
        ticket_id="TKT-DOES-NOT-EXIST",
        task_type="REPAIR",
        department="ENGINEERING",
        title="不存在的工单任务",
        idempotency_key="missing-ticket-task",
    )
    assert result == {"ok": False, "error": "ticket_not_found"}


def test_task_rejects_closed_ticket(services):
    tickets, tasks, ticket_id = services
    tickets.update_ticket(ticket_id, "CANCELLED", "guest")
    result = create_task(tasks, ticket_id)
    assert result == {"ok": False, "error": "ticket_not_open_for_tasks"}


def test_task_idempotency_returns_existing_task(services):
    _, tasks, ticket_id = services
    first = create_task(tasks, ticket_id, "same-key")
    second = create_task(tasks, ticket_id, "same-key")

    assert first["created"] is True
    assert second["created"] is False
    assert second["deduplicated_by"] == "idempotency_key"
    assert second["task"]["task_id"] == first["task"]["task_id"]
    assert len(tasks.list_events(first["task"]["task_id"])) == 1


def test_idempotency_key_cannot_be_reused_for_another_ticket(services, tmp_path):
    tickets, tasks, ticket_id = services
    other = tickets.create_ticket(
        "guest-2", "需要清洁", "CLEANING",
        booking_id="BOOK-200", idempotency_key="ticket-request-2",
    )
    first = create_task(tasks, ticket_id, "reused-key")
    second = create_task(tasks, other["ticket"]["ticket_id"], "reused-key")

    assert first["created"] is True
    assert second == {"ok": False, "error": "idempotency_key_conflict"}


def test_one_ticket_can_have_multiple_department_tasks(services):
    _, tasks, ticket_id = services
    repair = create_task(tasks, ticket_id, "repair-task")
    cleaning = tasks.create_task(
        ticket_id, "CLEANING", "HOUSEKEEPING", "检查客房卫生",
        idempotency_key="cleaning-task",
        actor_id="frontdesk-1", actor_role="FRONT_DESK",
    )
    assert repair["created"] is True
    assert cleaning["created"] is True
    assert len(tasks.list_tasks(ticket_id=ticket_id)) == 2


@pytest.mark.parametrize("invalid_department", ["ENGINEERING; DROP TABLE tasks", "UNKNOWN"])
def test_invalid_department_is_rejected(services, invalid_department):
    _, tasks, ticket_id = services
    result = tasks.create_task(
        ticket_id, "REPAIR", invalid_department, "测试任务",
        idempotency_key="invalid-department",
    )
    assert result == {"ok": False, "error": "invalid_department"}


def test_task_state_machine_and_completion_requires_result(services):
    _, tasks, ticket_id = services
    task = create_task(tasks, ticket_id)["task"]
    task_id = task["task_id"]

    completed_early = tasks.transition_task(
        task_id, "COMPLETED", "engineer-1", "ENGINEER",
    )
    assert completed_early == {"ok": False, "error": "result_summary_required"}

    accepted = tasks.transition_task(
        task_id, "ACCEPTED", "engineer-1", "ENGINEER",
        assignee_id="engineer-1",
    )
    assert accepted["ok"] is True
    started = tasks.transition_task(
        task_id, "IN_PROGRESS", "engineer-1", "ENGINEER",
    )
    assert started["ok"] is True
    completed = tasks.transition_task(
        task_id, "COMPLETED", "engineer-1", "ENGINEER",
        result_summary="已检查电源并更换故障部件，空调恢复制冷",
    )
    assert completed["ok"] is True
    assert completed["task"]["status"] == "COMPLETED"

    invalid_reopen = tasks.transition_task(
        task_id, "IN_PROGRESS", "engineer-1", "ENGINEER",
    )
    assert invalid_reopen["ok"] is False
    assert invalid_reopen["error"] == "invalid_transition"

    events = tasks.list_events(task_id)
    assert [event["to_status"] for event in events] == [
        "OPEN", "ACCEPTED", "IN_PROGRESS", "COMPLETED"
    ]


def test_task_and_event_are_rolled_back_together(services):
    _, tasks, ticket_id = services
    with tasks._connection(write=True) as conn:
        conn.execute("""
            CREATE TRIGGER reject_task_event
            BEFORE INSERT ON task_events
            BEGIN
                SELECT RAISE(ABORT, 'forced event failure');
            END;
        """)

    with pytest.raises(sqlite3.IntegrityError, match="forced event failure"):
        create_task(tasks, ticket_id, "rollback-key")

    assert tasks.list_tasks(ticket_id=ticket_id) == []


def test_task_service_requires_ticket_schema(tmp_path):
    with pytest.raises(RuntimeError, match="tickets_table_missing"):
        TaskService(tmp_path / "empty.sqlite3")



def test_task_creation_is_idempotent_under_concurrent_requests(services):
    _, tasks, ticket_id = services

    def submit(_):
        return create_task(tasks, ticket_id, "concurrent-same-key")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))

    assert all(result["ok"] is True for result in results)
    assert sum(result["created"] for result in results) == 1
    task_ids = {result["task"]["task_id"] for result in results}
    assert len(task_ids) == 1
    task_id = next(iter(task_ids))
    assert len(tasks.list_tasks(ticket_id=ticket_id)) == 1
    assert len(tasks.list_events(task_id)) == 1


def test_status_update_and_event_roll_back_together(services):
    _, tasks, ticket_id = services
    task_id = create_task(tasks, ticket_id)["task"]["task_id"]
    accepted = tasks.transition_task(
        task_id, "ACCEPTED", "engineer-1", "ENGINEER",
        assignee_id="engineer-1",
    )
    assert accepted["ok"] is True

    with tasks._connection(write=True) as conn:
        conn.execute("""
            CREATE TRIGGER reject_status_event
            BEFORE INSERT ON task_events
            WHEN NEW.event_type = 'TASK_STATUS_CHANGED'
            BEGIN
                SELECT RAISE(ABORT, 'forced status event failure');
            END;
        """)

    with pytest.raises(sqlite3.IntegrityError, match="forced status event failure"):
        tasks.transition_task(
            task_id, "IN_PROGRESS", "engineer-1", "ENGINEER",
        )

    assert tasks.get_task(task_id)["status"] == "ACCEPTED"
    events = tasks.list_events(task_id)
    assert [event["to_status"] for event in events] == ["OPEN", "ACCEPTED"]


def test_legacy_task_events_are_migrated_with_deterministic_sequence(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    tickets = TicketService(db_path)
    ticket = tickets.create_ticket(
        "guest-legacy", "空调不制冷", "MAINTENANCE",
        booking_id="BOOK-LEGACY", idempotency_key="legacy-ticket",
    )
    tasks = TaskService(db_path)
    task = create_task(tasks, ticket["ticket"]["ticket_id"], "legacy-task")
    task_id = task["task"]["task_id"]

    # Recreate the pre-sequence schema to simulate a database from the
    # earlier TaskService iteration, preserving existing event rows.
    with tasks._connection(write=True) as conn:
        conn.execute("DROP TABLE task_events")
        conn.execute("""
            CREATE TABLE task_events (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                from_status TEXT,
                to_status TEXT,
                actor_id TEXT NOT NULL,
                actor_role TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT
            )
        """)
        conn.executemany("""
            INSERT INTO task_events (
                event_id, task_id, event_type, from_status, to_status,
                actor_id, actor_role, payload_json, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)
        """, [
            ("legacy-1", task_id, "TASK_CREATED", None, "OPEN",
             "frontdesk-1", "FRONT_DESK", "{}", "2026-01-01T00:00:00+00:00"),
            ("legacy-2", task_id, "TASK_STATUS_CHANGED", "OPEN", "ACCEPTED",
             "engineer-1", "ENGINEER", "{}", "2026-01-01T00:00:00+00:00"),
        ])

    migrated = TaskService(db_path)
    events = migrated.list_events(task_id)
    assert [event["event_id"] for event in events] == ["legacy-1", "legacy-2"]
    assert [event["sequence_no"] for event in events] == [1, 2]


def test_task_events_are_append_only_at_database_boundary(services):
    _, tasks, ticket_id = services
    task_id = create_task(tasks, ticket_id)["task"]["task_id"]

    with tasks._connection(write=True) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="task_events_are_append_only"):
            conn.execute(
                "UPDATE task_events SET actor_id='tampered' WHERE task_id=?",
                (task_id,),
            )
        with pytest.raises(sqlite3.IntegrityError, match="task_events_are_append_only"):
            conn.execute(
                "DELETE FROM task_events WHERE task_id=?",
                (task_id,),
            )

    assert len(tasks.list_events(task_id)) == 1



def test_idempotent_retry_returns_existing_task_after_ticket_closure(services):
    tickets, tasks, ticket_id = services
    first = create_task(tasks, ticket_id, "retry-after-close")
    tickets.update_ticket(ticket_id, "CANCELLED", "guest")

    retry = create_task(tasks, ticket_id, "retry-after-close")

    assert retry["ok"] is True
    assert retry["created"] is False
    assert retry["task"]["task_id"] == first["task"]["task_id"]
    assert len(tasks.list_tasks(ticket_id=ticket_id)) == 1


def test_task_creation_requires_actor_role(services):
    _, tasks, ticket_id = services
    result = tasks.create_task(
        ticket_id=ticket_id,
        task_type="REPAIR",
        department="ENGINEERING",
        title="缺少操作角色",
        idempotency_key="missing-actor-role",
        actor_id="frontdesk-1",
        actor_role="",
    )

    assert result == {"ok": False, "error": "actor_role_required"}



def test_task_creation_rejected_for_resolved_ticket(services):
    tickets, tasks, ticket_id = services
    assert tickets.update_ticket(ticket_id, "PROCESSING", "frontdesk-1")["ok"] is True
    assert tickets.update_ticket(ticket_id, "RESOLVED", "frontdesk-1")["ok"] is True

    result = create_task(tasks, ticket_id, "task-after-resolved")

    assert result == {"ok": False, "error": "ticket_not_open_for_tasks"}
    assert tasks.list_tasks(ticket_id=ticket_id) == []



def test_ticket_cannot_resolve_while_any_task_is_incomplete(services):
    tickets, tasks, ticket_id = services
    assert tickets.update_ticket(ticket_id, "PROCESSING", "frontdesk-1")["ok"] is True
    first = create_task(tasks, ticket_id, "resolve-guard-1")
    second = create_task(tasks, ticket_id, "resolve-guard-2")
    first_id = first["task"]["task_id"]
    second_id = second["task"]["task_id"]

    for task_id in (first_id, second_id):
        assert tasks.transition_task(task_id, "ACCEPTED", "staff-1", "ENGINEER")["ok"] is True
        assert tasks.transition_task(task_id, "IN_PROGRESS", "staff-1", "ENGINEER")["ok"] is True
    assert tasks.transition_task(
        first_id, "COMPLETED", "staff-1", "ENGINEER",
        result_summary="维修完成",
    )["ok"] is True

    blocked = tickets.update_ticket(ticket_id, "RESOLVED", "frontdesk-1")
    assert blocked == {
        "ok": False,
        "error": "tasks_not_completed",
        "pending_task_count": 1,
    }
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "PROCESSING"

    assert tasks.transition_task(
        second_id, "COMPLETED", "staff-1", "ENGINEER",
        result_summary="复核完成",
    )["ok"] is True
    resolved = tickets.update_ticket(ticket_id, "RESOLVED", "frontdesk-1")
    assert resolved["ok"] is True
    assert resolved["ticket"]["status"] == "RESOLVED"


def test_ticket_without_tasks_can_still_be_resolved(services):
    tickets, _, ticket_id = services
    assert tickets.update_ticket(ticket_id, "PROCESSING", "frontdesk-1")["ok"] is True
    resolved = tickets.update_ticket(ticket_id, "RESOLVED", "frontdesk-1")
    assert resolved["ok"] is True


def test_cancelling_ticket_cancels_open_tasks_and_records_audit_event(services):
    tickets, tasks, ticket_id = services
    task = create_task(tasks, ticket_id)["task"]

    cancelled = tickets.update_ticket(
        ticket_id, "CANCELLED", "guest", note="住客不再需要维修"
    )

    assert cancelled["ok"] is True
    assert cancelled["ticket"]["status"] == "CANCELLED"
    assert tasks.get_task(task["task_id"])["status"] == "CANCELLED"
    events = tasks.list_events(task["task_id"])
    assert events[-1]["from_status"] == "OPEN"
    assert events[-1]["to_status"] == "CANCELLED"
    assert events[-1]["actor_id"] == "guest"
    assert events[-1]["payload"]["note"] == "住客不再需要维修"
    assert events[-1]["payload"]["reason"] == "TICKET_CANCELLED"


@pytest.mark.parametrize("task_status", ["ACCEPTED", "IN_PROGRESS", "BLOCKED", "PENDING_REVIEW"])
def test_cancelling_ticket_with_operational_task_requires_manual_review(services, task_status):
    tickets, tasks, ticket_id = services
    task = create_task(tasks, ticket_id)["task"]
    task_id = task["task_id"]

    if task_status in {"ACCEPTED", "IN_PROGRESS", "BLOCKED", "PENDING_REVIEW"}:
        assert tasks.transition_task(
            task_id, "ACCEPTED", "staff-1", "ENGINEER"
        )["ok"] is True
    if task_status in {"IN_PROGRESS", "BLOCKED", "PENDING_REVIEW"}:
        assert tasks.transition_task(
            task_id, "IN_PROGRESS", "staff-1", "ENGINEER"
        )["ok"] is True
    if task_status in {"BLOCKED", "PENDING_REVIEW"}:
        next_status = "BLOCKED" if task_status == "BLOCKED" else "PENDING_REVIEW"
        assert tasks.transition_task(
            task_id, next_status, "staff-1", "ENGINEER"
        )["ok"] is True

    result = tickets.update_ticket(
        ticket_id, "CANCELLED", "guest", note="住客撤销请求"
    )

    assert result["ok"] is False
    assert result["error"] == "manual_review_required"
    assert result["pending_task_count"] == 1
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "SUBMITTED"
    assert tasks.get_task(task_id)["status"] == task_status


def test_guest_withdrawal_cancels_open_tasks_atomically(services):
    tickets, tasks, ticket_id = services
    task = create_task(tasks, ticket_id)["task"]

    result = tickets.withdraw_guest_ticket(
        ticket_id, "guest-1", note="我已经自行解决"
    )

    assert result["ok"] is True
    assert result["ticket"]["status"] == "CANCELLED"
    assert tasks.get_task(task["task_id"])["status"] == "CANCELLED"
    event = tasks.list_events(task["task_id"])[-1]
    assert event["actor_id"] == "guest-1"
    assert event["actor_role"] == "GUEST"
    assert event["payload"]["note"] == "我已经自行解决"


def test_guest_withdrawal_requires_manual_review_for_accepted_task(services):
    tickets, tasks, ticket_id = services
    task = create_task(tasks, ticket_id)["task"]
    assert tasks.transition_task(
        task["task_id"], "ACCEPTED", "staff-1", "ENGINEER"
    )["ok"] is True

    result = tickets.withdraw_guest_ticket(ticket_id, "guest-1")

    assert result["ok"] is False
    assert result["error"] == "manual_review_required"
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "SUBMITTED"
    assert tasks.get_task(task["task_id"])["status"] == "ACCEPTED"
