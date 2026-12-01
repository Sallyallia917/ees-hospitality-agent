import sqlite3

import pytest

from services.sqlite_uow import SQLiteUnitOfWork
from services.task_service import TaskService
from services.ticket_service import TicketService


def _services(db_path):
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)
    return tickets, tasks


def _create_ticket(tickets, key="uow-ticket"):
    result = tickets.create_ticket(
        guest_id="guest-uow",
        description="空调无法制冷",
        category="MAINTENANCE",
        booking_id="BOOK-UOW-1",
        idempotency_key=key,
        operation_id="operation-uow-1",
    )
    assert result["ok"] is True
    return result["ticket"]["ticket_id"]


def _create_task(tasks, ticket_id, key="uow-task"):
    return tasks.create_task(
        ticket_id=ticket_id,
        task_type="REPAIR",
        department="ENGINEERING",
        title="检查空调",
        description="检查空调不制冷",
        priority="HIGH",
        idempotency_key=key,
        actor_id="frontdesk-demo",
        actor_role="FRONT_DESK",
    )


def test_ticket_and_task_commit_in_one_unit_of_work(tmp_path):
    db_path = tmp_path / "uow-commit.sqlite3"
    tickets, tasks = _services(db_path)

    with SQLiteUnitOfWork(db_path):
        ticket_id = _create_ticket(tickets)
        task_result = _create_task(tasks, ticket_id)

        assert task_result["ok"] is True
        assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["ticket_id"] == ticket_id
        assert tasks.get_task(task_result["task"]["task_id"])["status"] == "OPEN"

    # New service instances prove that the records were committed to the file DB.
    reloaded_tickets, reloaded_tasks = _services(db_path)
    assert reloaded_tickets.get_ticket(ticket_id, staff=True)["ok"] is True
    assert len(reloaded_tasks.list_tasks(ticket_id=ticket_id)) == 1
    assert len(reloaded_tasks.list_events(task_result["task"]["task_id"])) == 1


def test_failure_after_task_creation_rolls_back_ticket_task_and_event(tmp_path):
    db_path = tmp_path / "uow-rollback.sqlite3"
    tickets, tasks = _services(db_path)
    ticket_id = None
    task_id = None

    with pytest.raises(RuntimeError, match="simulated_failure"):
        with SQLiteUnitOfWork(db_path):
            ticket_id = _create_ticket(tickets)
            task_result = _create_task(tasks, ticket_id)
            assert task_result["ok"] is True
            task_id = task_result["task"]["task_id"]
            raise RuntimeError("simulated_failure")

    # Both services read from the same durable database after rollback.
    assert tickets.get_ticket(ticket_id, staff=True)["ok"] is False
    assert tasks.list_tasks(ticket_id=ticket_id) == []
    assert tasks.list_events(task_id) == []


def test_services_reject_database_path_mismatch_inside_uow(tmp_path):
    db_path = tmp_path / "uow-main.sqlite3"
    other_path = tmp_path / "uow-other.sqlite3"
    tickets, _ = _services(db_path)
    other_tickets = TicketService(other_path)

    with SQLiteUnitOfWork(db_path):
        with pytest.raises(RuntimeError, match="unit_of_work_database_mismatch"):
            other_tickets.list_active_tickets("guest-uow")


def test_nested_unit_of_work_is_rejected(tmp_path):
    db_path = tmp_path / "uow-nested.sqlite3"

    with SQLiteUnitOfWork(db_path):
        with pytest.raises(RuntimeError, match="nested_unit_of_work_not_supported"):
            with SQLiteUnitOfWork(db_path):
                pass


def test_memory_database_is_rejected_for_shared_uow():
    with pytest.raises(ValueError, match="sqlite_uow_requires_file_database"):
        SQLiteUnitOfWork(":memory:")


def test_foreign_keys_are_enabled_on_unit_of_work_connection(tmp_path):
    db_path = tmp_path / "uow-fk.sqlite3"
    with SQLiteUnitOfWork(db_path) as uow:
        enabled = uow.connection.execute("PRAGMA foreign_keys").fetchone()[0]
        assert enabled == 1
