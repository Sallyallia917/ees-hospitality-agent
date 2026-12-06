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


def _create_linked_maintenance(services, operation_id):
    tickets, tasks, workflow = services
    result = workflow.submit_service_request(
        ticket_payload("ROOM_MAINTENANCE", operation_id),
        actor_id="guest-confirmed",
        actor_role="GUEST_CONFIRMED",
    )
    assert result["ok"] is True
    return tickets, tasks, workflow, result["ticket"], result["tasks"][0]


def test_task_transition_syncs_ticket_through_lifecycle(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "sync-lifecycle"
    )
    task_id = task["task_id"]
    ticket_id = ticket["ticket_id"]

    accepted = workflow.transition_task(
        task_id, "ACCEPTED", "staff-1", "DEMO_STAFF",
        assignee_id="engineer-1",
    )
    assert accepted["ok"] is True
    assert accepted["ticket_sync"]["changed"] is True
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "ASSIGNED"

    started = workflow.transition_task(
        task_id, "IN_PROGRESS", "staff-1", "DEMO_STAFF"
    )
    assert started["ok"] is True
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "PROCESSING"

    completed = workflow.transition_task(
        task_id, "COMPLETED", "staff-1", "DEMO_STAFF",
        result_summary="已更换空调控制板，试运行正常",
    )
    assert completed["ok"] is True
    assert completed["ticket_sync"]["changed"] is False
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "PROCESSING"
    confirmed = tickets.update_ticket(
        ticket_id, "RESOLVED", "frontdesk-1", note="工作人员确认维修结果"
    )
    assert confirmed["ok"] is True
    assert confirmed["ticket"]["status"] == "RESOLVED"


def test_multiple_tasks_resolve_ticket_only_after_all_completed(services):
    tickets, tasks, workflow, ticket, first = _create_linked_maintenance(
        services, "sync-multiple"
    )
    second_result = tasks.create_task(
        ticket_id=ticket["ticket_id"],
        task_type="FRONT_DESK_REVIEW",
        department="FRONT_DESK",
        title="前台确认维修结果",
        idempotency_key="sync-multiple-second-task",
        actor_id="workflow",
        actor_role="SYSTEM",
    )
    assert second_result["ok"] is True
    first_id, second_id = first["task_id"], second_result["task"]["task_id"]

    for task_id in (first_id, second_id):
        assert workflow.transition_task(
            task_id, "ACCEPTED", "staff-1", "DEMO_STAFF"
        )["ok"] is True
        assert workflow.transition_task(
            task_id, "IN_PROGRESS", "staff-1", "DEMO_STAFF"
        )["ok"] is True

    first_done = workflow.transition_task(
        first_id, "COMPLETED", "staff-1", "DEMO_STAFF",
        result_summary="维修已完成",
    )
    assert first_done["ok"] is True
    assert first_done["ticket_sync"]["changed"] is False
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "PROCESSING"

    second_done = workflow.transition_task(
        second_id, "COMPLETED", "staff-1", "DEMO_STAFF",
        result_summary="前台已确认",
    )
    assert second_done["ok"] is True
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "PROCESSING"
    confirmed = tickets.update_ticket(
        ticket["ticket_id"], "RESOLVED", "frontdesk-1",
        note="工作人员确认所有服务事项完成",
    )
    assert confirmed["ok"] is True
    assert confirmed["ticket"]["status"] == "RESOLVED"


def test_blocked_task_escalates_ticket_and_resumes_processing(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "sync-blocked"
    )
    task_id = task["task_id"]
    assert workflow.transition_task(
        task_id, "ACCEPTED", "staff-1", "DEMO_STAFF"
    )["ok"] is True
    assert workflow.transition_task(
        task_id, "IN_PROGRESS", "staff-1", "DEMO_STAFF"
    )["ok"] is True

    blocked = workflow.transition_task(
        task_id, "BLOCKED", "staff-1", "DEMO_STAFF",
        note="需要更换配件",
    )
    assert blocked["ok"] is True
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "ESCALATED"

    resumed = workflow.transition_task(
        task_id, "IN_PROGRESS", "staff-1", "DEMO_STAFF"
    )
    assert resumed["ok"] is True
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "PROCESSING"


def test_guest_progress_is_owner_scoped_and_hides_staff_fields(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "guest-progress"
    )
    assert workflow.transition_task(
        task["task_id"], "ACCEPTED", "staff-secret-id", "DEMO_STAFF",
        assignee_id="private-assignee",
    )["ok"] is True

    progress = workflow.get_guest_ticket_progress(
        ticket["ticket_id"], "CUST-WORKFLOW"
    )
    assert progress["ok"] is True
    assert progress["progress_label"] == "工作人员已接单，等待开始处理"
    assert len(progress["tasks"]) == 1
    assert "assignee_id" not in progress["tasks"][0]
    assert "description" not in progress["tasks"][0]
    assert workflow.get_guest_ticket_progress(
        ticket["ticket_id"], "OTHER-GUEST"
    ) == {"ok": False, "error": "not_found"}


def test_guest_progress_includes_result_only_after_task_completion(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "guest-result"
    )
    for status in ("ACCEPTED", "IN_PROGRESS"):
        assert workflow.transition_task(
            task["task_id"], status, "staff-1", "DEMO_STAFF"
        )["ok"] is True
    assert workflow.get_guest_ticket_progress(
        ticket["ticket_id"], "CUST-WORKFLOW"
    )["tasks"][0]["result_summary"] is None

    completed = workflow.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "DEMO_STAFF",
        result_summary="已更换故障部件，设备运行正常",
    )
    assert completed["ok"] is True
    progress = workflow.get_guest_ticket_progress(
        ticket["ticket_id"], "CUST-WORKFLOW"
    )
    assert progress["progress_label"] == "服务任务已完成，等待工作人员确认结果"
    assert progress["tasks"][0]["result_summary"] == "已更换故障部件，设备运行正常"


def test_task_sync_does_not_reopen_manually_advanced_ticket(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "sync-no-downgrade"
    )
    assert tickets.update_ticket(
        ticket["ticket_id"], "PROCESSING", "manual-staff"
    )["ok"] is True

    accepted = workflow.transition_task(
        task["task_id"], "ACCEPTED", "staff-1", "DEMO_STAFF"
    )
    assert accepted["ok"] is True
    assert accepted["ticket_sync"]["changed"] is False
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "PROCESSING"


def test_task_transition_reports_ticket_sync_failure(services, monkeypatch):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "sync-failure"
    )
    original = tickets.update_ticket

    def fail_sync(*args, **kwargs):
        return {"ok": False, "error": "forced_sync_failure"}

    monkeypatch.setattr(tickets, "update_ticket", fail_sync)
    result = workflow.transition_task(
        task["task_id"], "ACCEPTED", "staff-1", "DEMO_STAFF"
    )
    assert result["ok"] is True
    assert result["ticket_sync"]["ok"] is False
    assert result["ticket_sync"]["error"] == "ticket_status_sync_failed"
    assert tasks.get_task(task["task_id"])["status"] == "ACCEPTED"

    monkeypatch.setattr(tickets, "update_ticket", original)
    retry = workflow.sync_ticket_status(ticket["ticket_id"])
    assert retry["ok"] is True
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "ASSIGNED"



def test_terminal_ticket_is_reused_without_creating_another_task(services):
    tickets, tasks, workflow = services
    payload = ticket_payload("ROOM_MAINTENANCE", "permanent-dedup")
    first = workflow.submit_service_request(payload)
    ticket_id = first["ticket"]["ticket_id"]
    task_id = first["tasks"][0]["task_id"]

    for status in ("ACCEPTED", "IN_PROGRESS", "COMPLETED"):
        kwargs = {"result_summary": "维修已完成"} if status == "COMPLETED" else {}
        assert workflow.transition_task(
            task_id, status, "staff-1", "DEMO_STAFF", **kwargs
        )["ok"] is True

    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "PROCESSING"

    # A fresh operation/idempotency key simulates a later progress enquiry
    # being misrouted into the service-request submission path.
    retry_payload = dict(payload)
    retry_payload["idempotency_key"] = "guest:later-progress-enquiry:ticket"
    retry_payload["operation_id"] = "later-progress-enquiry"
    second = workflow.submit_service_request(retry_payload)

    assert second["ok"] is True
    assert second["ticket"]["ticket_id"] == ticket_id
    assert second["ticket_created"] is False
    assert second["task_created"] is False
    assert [task["task_id"] for task in second["tasks"]] == [task_id]
    assert len(tasks.list_tasks(ticket_id=ticket_id)) == 1


def test_completed_tasks_wait_for_explicit_ticket_resolution(services):
    tickets, tasks, workflow, ticket, task = _create_linked_maintenance(
        services, "manual-resolution"
    )
    for status in ("ACCEPTED", "IN_PROGRESS", "COMPLETED"):
        kwargs = {"result_summary": "维修已完成"} if status == "COMPLETED" else {}
        assert workflow.transition_task(
            task["task_id"], status, "staff-1", "DEMO_STAFF", **kwargs
        )["ok"] is True

    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "PROCESSING"
    resolved = tickets.update_ticket(
        ticket["ticket_id"], "RESOLVED", "frontdesk-1",
        note="工作人员已确认住客问题解决",
    )
    assert resolved["ok"] is True
    assert resolved["ticket"]["status"] == "RESOLVED"


def test_canonical_ticket_lookup_reuses_terminal_ticket(services):
    tickets, _, _ = services
    original = tickets.create_ticket(
        "CUST-WORKFLOW", "空调不制冷", "STAY_SERVICE",
        booking_id="BOOK-CANONICAL",
        idempotency_key="canonical-first",
        metadata={"issue_type": "ROOM_MAINTENANCE"},
    )
    ticket_id = original["ticket"]["ticket_id"]
    assert tickets.update_ticket(ticket_id, "PROCESSING", "staff")["ok"] is True
    assert tickets.update_ticket(ticket_id, "RESOLVED", "staff")["ok"] is True

    repeated = tickets.create_ticket(
        "CUST-WORKFLOW", "再次询问空调维修进度", "STAY_SERVICE",
        booking_id="BOOK-CANONICAL",
        idempotency_key="canonical-second",
        metadata={"issue_type": "ROOM_MAINTENANCE"},
    )
    assert repeated["ok"] is True
    assert repeated["created"] is False
    assert repeated["ticket"]["ticket_id"] == ticket_id
    assert tickets.get_ticket_by_booking_issue(
        "BOOK-CANONICAL", "ROOM_MAINTENANCE", "CUST-WORKFLOW"
    )["ticket_id"] == ticket_id
