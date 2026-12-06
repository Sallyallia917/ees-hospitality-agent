import sqlite3

from services.task_service import TaskService
from services.ticket_service import TicketService


def _make_canonical_and_duplicate(tmp_path):
    db_path = tmp_path / "dedup.sqlite3"
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)

    canonical = tickets.create_ticket(
        "guest-1", "空调不制冷", "STAY_SERVICE",
        booking_id="BOOK-DEDUP",
        idempotency_key="canonical-ticket",
        metadata={"issue_type": "ROOM_MAINTENANCE"},
    )["ticket"]
    duplicate = tickets.create_ticket(
        "guest-1", "空调不制冷（重复提交）", "STAY_SERVICE",
        booking_id="BOOK-OTHER",
        idempotency_key="duplicate-ticket",
        metadata={"issue_type": "ROOM_MAINTENANCE"},
    )["ticket"]

    task = tasks.create_task(
        duplicate["ticket_id"], "REPAIR", "ENGINEERING", "重复维修任务",
        idempotency_key="duplicate-task",
        actor_id="frontdesk", actor_role="FRONT_DESK",
    )["task"]

    with tickets._connection(write=True) as conn:
        conn.execute(
            "UPDATE tickets SET booking_id=?, duplicate_of_ticket_id=? WHERE ticket_id=?",
            ("BOOK-DEDUP", canonical["ticket_id"], duplicate["ticket_id"]),
        )
    return tickets, tasks, canonical, duplicate, task


def test_duplicate_ticket_is_resolved_to_canonical_for_idempotent_retry(tmp_path):
    tickets, _, canonical, duplicate, _ = _make_canonical_and_duplicate(tmp_path)

    retry = tickets.create_ticket(
        "guest-1", "再次提交空调维修", "STAY_SERVICE",
        booking_id="BOOK-DEDUP",
        idempotency_key="duplicate-ticket",
        metadata={"issue_type": "ROOM_MAINTENANCE"},
    )

    assert retry["ok"] is True
    assert retry["created"] is False
    assert retry["ticket"]["ticket_id"] == canonical["ticket_id"]
    assert duplicate["ticket_id"] != canonical["ticket_id"]


def test_duplicate_ticket_is_read_only_and_hidden_from_default_lists(tmp_path):
    tickets, _, canonical, duplicate, _ = _make_canonical_and_duplicate(tmp_path)

    listed = tickets.list_tickets(guest_id="guest-1")
    assert [row["ticket_id"] for row in listed] == [canonical["ticket_id"]]
    history = tickets.list_tickets(guest_id="guest-1", include_duplicates=True)
    assert {row["ticket_id"] for row in history} == {
        canonical["ticket_id"], duplicate["ticket_id"]
    }

    blocked = tickets.update_ticket(
        duplicate["ticket_id"], "CANCELLED", "staff"
    )
    assert blocked == {
        "ok": False,
        "error": "duplicate_ticket_read_only",
        "canonical_ticket_id": canonical["ticket_id"],
    }

    resolved = tickets.get_canonical_ticket_by_id(
        duplicate["ticket_id"], guest_id="guest-1"
    )
    assert resolved["ticket_id"] == canonical["ticket_id"]
    assert tickets.get_canonical_ticket_by_id(
        duplicate["ticket_id"], guest_id="other-guest"
    ) is None


def test_duplicate_task_is_preserved_but_hidden_and_cannot_transition(tmp_path):
    _, tasks, canonical, duplicate, task = _make_canonical_and_duplicate(tmp_path)

    assert tasks.list_tasks(ticket_id=canonical["ticket_id"]) == []
    assert tasks.list_tasks(ticket_id=duplicate["ticket_id"]) == []
    archived = tasks.list_tasks(
        ticket_id=duplicate["ticket_id"], include_duplicate_tickets=True
    )
    assert [item["task_id"] for item in archived] == [task["task_id"]]

    blocked = tasks.transition_task(
        task["task_id"], "ACCEPTED", "staff", "DEMO_STAFF"
    )
    assert blocked == {
        "ok": False,
        "error": "duplicate_ticket_task_read_only",
        "canonical_ticket_id": canonical["ticket_id"],
    }

    with sqlite3.connect(tasks.db_path) as conn:
        status = conn.execute(
            "SELECT status FROM tasks WHERE task_id=?", (task["task_id"],)
        ).fetchone()[0]
    assert status == "OPEN"
