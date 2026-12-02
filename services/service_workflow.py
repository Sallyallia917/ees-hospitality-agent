"""Application-level orchestration for guest service requests and staff tasks.

This workflow coordinates existing domain services. It does not perform real
hotel dispatch, maintenance, cleaning, or invoice issuance.
"""
from __future__ import annotations


TASK_PLANS = {
    "ROOM_MAINTENANCE": {
        "task_type": "REPAIR",
        "department": "ENGINEERING",
        "title": "客房设施维修",
    },
    "ROOM_CLEANING": {
        "task_type": "CLEANING",
        "department": "HOUSEKEEPING",
        "title": "客房清洁服务",
    },
    "INVOICE": {
        "task_type": "BILLING_REVIEW",
        "department": "FINANCE",
        "title": "发票申请审核",
    },
}


class ServiceWorkflow:
    """Coordinate Ticket creation with idempotent staff Task generation."""

    def __init__(self, ticket_service, task_service):
        self.ticket_service = ticket_service
        self.task_service = task_service

    def submit_service_request(self, ticket_payload, actor_id="ees-service-workflow",
                               actor_role="SYSTEM"):
        ticket_result = self.ticket_service.create_ticket(**ticket_payload)
        if not ticket_result.get("ok"):
            return {
                "ok": False,
                "error": "ticket_creation_failed",
                "details": ticket_result.get("error"),
            }

        ticket = ticket_result["ticket"]
        issue_type = ticket.get("issue_type") or (ticket.get("metadata") or {}).get("issue_type")
        plan = TASK_PLANS.get(issue_type)
        if plan is None:
            return {
                "ok": True,
                "ticket": ticket,
                "tasks": [],
                "task_required": False,
                "ticket_created": bool(ticket_result.get("created")),
            }

        # Ticket ID scopes the task key. Replaying the same confirmed request
        # or retrying after a partial failure cannot create a duplicate Task.
        task_result = self.task_service.create_task(
            ticket_id=ticket["ticket_id"],
            task_type=plan["task_type"],
            department=plan["department"],
            title=plan["title"],
            description=ticket.get("description") or "",
            priority=ticket.get("priority") or "NORMAL",
            idempotency_key=(
                f"service-workflow:{ticket['ticket_id']}:{plan['task_type']}:v1"
            ),
            actor_id=actor_id,
            actor_role=actor_role,
        )
        if not task_result.get("ok"):
            return {
                "ok": False,
                "error": "task_creation_failed",
                "details": task_result.get("error"),
                "ticket": ticket,
                "tasks": [],
                "ticket_created": bool(ticket_result.get("created")),
            }

        return {
            "ok": True,
            "ticket": ticket,
            "tasks": [task_result["task"]],
            "task_required": True,
            "ticket_created": bool(ticket_result.get("created")),
            "task_created": bool(task_result.get("created")),
        }
