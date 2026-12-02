from datetime import datetime, timedelta, timezone

import pytest

from services.booking_service import BookingService
from services.conversation_orchestrator import ConversationOrchestrator
from services.identity import Principal
from services.service_workflow import ServiceWorkflow
from services.task_service import TaskService
from services.ticket_service import TicketService


@pytest.fixture
def services(tmp_path):
    db_path = tmp_path / "workflow.sqlite3"
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)
    return tickets, tasks, ServiceWorkflow(tickets, tasks)


def ticket_payload(issue_type, operation_id):
    return {
        "guest_id": "CUST-WORKFLOW",
        "booking_id": f"BOOK-{operation_id}",
        "category": "STAY_SERVICE" if issue_type != "INVOICE" else "BILLING_DOCUMENT",
        "description": f"测试请求：{issue_type}",
        "priority": "NORMAL",
        "idempotency_key": f"guest:{operation_id}:ticket",
        "operation_id": operation_id,
        "metadata": {"issue_type": issue_type, "user_confirmed": True},
    }


@pytest.mark.parametrize(
    ("issue_type", "task_type", "department"),
    [
        ("ROOM_MAINTENANCE", "REPAIR", "ENGINEERING"),
        ("ROOM_CLEANING", "CLEANING", "HOUSEKEEPING"),
        ("INVOICE", "BILLING_REVIEW", "FINANCE"),
    ],
)
def test_workflow_creates_ticket_and_mapped_task(services, issue_type, task_type, department):
    tickets, tasks, workflow = services

    result = workflow.submit_service_request(
        ticket_payload(issue_type, f"op-{issue_type}"),
        actor_id="guest-confirmed",
        actor_role="GUEST_CONFIRMED",
    )

    assert result["ok"] is True
    assert result["task_required"] is True
    assert result["ticket"]["issue_type"] == issue_type
    assert len(result["tasks"]) == 1
    task = result["tasks"][0]
    assert task["ticket_id"] == result["ticket"]["ticket_id"]
    assert task["task_type"] == task_type
    assert task["department"] == department
    assert task["status"] == "OPEN"
    assert len(tasks.list_events(task["task_id"])) == 1
    assert tickets.get_ticket(result["ticket"]["ticket_id"], staff=True)["ok"] is True


def test_workflow_does_not_create_operational_task_for_complaint(services):
    _, tasks, workflow = services
    result = workflow.submit_service_request(
        ticket_payload("NOISE", "op-noise")
    )

    assert result["ok"] is True
    assert result["task_required"] is False
    assert result["tasks"] == []
    assert tasks.list_tasks(ticket_id=result["ticket"]["ticket_id"]) == []


def test_workflow_retry_reuses_ticket_and_task(services):
    _, tasks, workflow = services
    payload = ticket_payload("ROOM_MAINTENANCE", "op-retry")

    first = workflow.submit_service_request(payload)
    second = workflow.submit_service_request(payload)

    assert first["ok"] is True
    assert second["ok"] is True
    assert first["ticket"]["ticket_id"] == second["ticket"]["ticket_id"]
    assert first["tasks"][0]["task_id"] == second["tasks"][0]["task_id"]
    assert len(tasks.list_tasks(ticket_id=first["ticket"]["ticket_id"])) == 1
    assert len(tasks.list_events(first["tasks"][0]["task_id"])) == 1


def test_guest_confirmation_creates_ticket_and_task_through_workflow(tmp_path):
    db_path = tmp_path / "conversation-workflow.sqlite3"
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)
    workflow = ServiceWorkflow(tickets, tasks)
    agent = ConversationOrchestrator(
        BookingService(), tickets, service_workflow=workflow
    )
    now = datetime.now(timezone.utc)
    guest = Principal(
        principal_id="DEMO-PRINCIPAL-CUST-001",
        customer_id="CUST-001",
        auth_method="demo_pin",
        authenticated_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=20)).isoformat(),
    )
    context = {}

    first = agent.handle_booking_query(
        "空调不制冷", principal=guest, context=context
    )
    assert first["status"] == "needs_clarification"

    selected = agent.handle_booking_query(
        "第一笔", principal=guest, context=context
    )
    assert selected["status"] == "awaiting_ticket_confirmation"

    created = agent.handle_booking_query(
        "确认", principal=guest, context=context
    )

    assert created["status"] == "ticket_created"
    ticket = created["data"]["ticket"]
    linked_tasks = tasks.list_tasks(ticket_id=ticket["ticket_id"])
    assert len(linked_tasks) == 1
    assert linked_tasks[0]["task_type"] == "REPAIR"
    assert linked_tasks[0]["department"] == "ENGINEERING"
    assert created["data"]["tasks"][0]["task_id"] == linked_tasks[0]["task_id"]
