import sqlite3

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
