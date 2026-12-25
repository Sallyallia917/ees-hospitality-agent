from datetime import datetime, timedelta, timezone

from services.refund_appeal_service import RefundAppealService
from services.refund_case_service import RefundCaseService
from services.refund_followup_task_coordinator import RefundFollowupTaskCoordinator
from services.refund_negotiation_service import RefundNegotiationService
from services.quote_service import QuoteService
from services.task_service import TaskService
from services.ticket_service import TicketService


def _setup(tmp_path, terminal=True):
    db = tmp_path / "followup-tasks.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    tasks = TaskService(db)
    ticket = tickets.create_ticket(
        guest_id="guest-1",
        description="退款申请",
        category="TRANSACTION_ORDER",
        booking_id="BOOK-FOLLOWUP-1",
        idempotency_key="ticket-followup-1",
        metadata={"issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"],
        booking_id="BOOK-FOLLOWUP-1",
        guest_id="guest-1",
        decision={"decision": "MANUAL_REVIEW"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"},
        idempotency_key="case-followup-1",
    )["case"]
    if terminal:
        assert tickets.update_ticket(ticket["ticket_id"], "CANCELLED", "staff-1")["ok"]
    appeals = RefundAppealService(db)
    quotes = QuoteService(db)
    negotiations = RefundNegotiationService(db)
    coordinator = RefundFollowupTaskCoordinator(tasks, cases, appeals, negotiations)
    return tickets, cases, tasks, appeals, negotiations, quotes, coordinator, ticket, case


def test_appeal_creates_one_followup_task_on_terminal_ticket(tmp_path):
    tickets, cases, tasks, appeals, _, _, coordinator, ticket, case = _setup(tmp_path)
    assert cases.update_status(
        case["refund_case_id"], "REJECTED", "staff-1", "审核拒绝"
    )["ok"]
    appeal = appeals.create_appeal(
        case["refund_case_id"], "guest-1", "补充新证据",
        [{"type": "document", "reference": "receipt-1"}],
        facts={"new_fact": "此前未提供的支付凭证"},
        idempotency_key="appeal-followup-1",
    )["appeal"]

    first = coordinator.ensure_appeal_review_task(appeal["appeal_id"])
    replay = coordinator.ensure_appeal_review_task(appeal["appeal_id"])

    assert first["ok"] and first["created"] is True
    assert replay["ok"] and replay["created"] is False
    assert first["task"]["task_id"] == replay["task"]["task_id"]
    assert first["task"]["task_type"] == "REFUND_APPEAL_REVIEW"
    assert first["task"]["refund_case_id"] == case["refund_case_id"]
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "CANCELLED"
    assert len(tasks.list_tasks(refund_case_id=case["refund_case_id"])) == 1


def test_negotiation_response_event_creates_idempotent_task(tmp_path):
    tickets, _, tasks, _, negotiations, quotes, coordinator, ticket, case = _setup(
        tmp_path, terminal=True
    )
    expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    quote = quotes.create_quote(
        case["refund_case_id"], 5000, "CNY", expiry, "staff-1"
    )["quote"]
    assert quotes.record_user_decision(
        quote["quote_id"], "DECLINE", "guest-1"
    )["ok"]
    negotiation = negotiations.create_negotiation(
        case["refund_case_id"], quote["quote_id"], "guest-1",
        "希望继续协商", "negotiation-open-1",
    )["negotiation"]
    response = negotiations.record_response(
        negotiation["negotiation_id"], "COUNTER_PROPOSED",
        "guest-1", "希望重新考虑退款金额", "guest-response-1",
    )
    event_id = response["event"]["event_id"]

    first = coordinator.ensure_negotiation_response_task(
        negotiation["negotiation_id"], event_id
    )
    replay = coordinator.ensure_negotiation_response_task(
        negotiation["negotiation_id"], event_id
    )

    assert first["ok"] and first["created"] is True
    assert replay["ok"] and replay["created"] is False
    assert first["task"]["task_type"] == "REFUND_NEGOTIATION_RESPONSE"
    assert first["task"]["refund_case_id"] == case["refund_case_id"]
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "CANCELLED"
    assert len(tasks.list_tasks(refund_case_id=case["refund_case_id"])) == 1


def test_terminal_ticket_rejects_generic_task_but_accepts_only_linked_followup(tmp_path):
    tickets, _, tasks, _, _, _, _, ticket, case = _setup(tmp_path)
    generic = tasks.create_task(
        ticket["ticket_id"], "REPAIR", "ENGINEERING", "普通维修",
        idempotency_key="generic-terminal-task",
    )
    missing_case = tasks.create_task(
        ticket["ticket_id"], "REFUND_APPEAL_REVIEW", "MANAGEMENT", "退款申诉审核",
        idempotency_key="missing-case-followup",
    )
    mismatched_case = tasks.create_task(
        ticket["ticket_id"], "REFUND_APPEAL_REVIEW", "MANAGEMENT", "退款申诉审核",
        idempotency_key="mismatched-case-followup", refund_case_id="NOT-A-CASE",
    )

    assert generic == {"ok": False, "error": "ticket_not_open_for_tasks"}
    assert missing_case == {
        "ok": False, "error": "refund_case_required_for_followup_task"
    }
    assert mismatched_case == {"ok": False, "error": "refund_case_not_found"}
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "CANCELLED"


def test_appeal_task_requires_structured_review_evidence(tmp_path):
    tickets, cases, tasks, appeals, _, _, coordinator, ticket, case = _setup(tmp_path)
    assert cases.update_status(
        case["refund_case_id"], "REJECTED", "staff-1", "审核拒绝"
    )["ok"]
    appeal = appeals.create_appeal(
        case["refund_case_id"], "guest-1", "补充证据",
        [{"type": "document", "reference": "receipt-2"}],
        idempotency_key="appeal-review-evidence-1",
    )["appeal"]
    task = coordinator.ensure_appeal_review_task(appeal["appeal_id"])["task"]

    incomplete = tasks.transition_task(
        task["task_id"], "COMPLETED", "reviewer-1", "MANAGER",
        result_summary="审核完成",
        result_evidence={"appeal_id": appeal["appeal_id"]},
    )
    assert incomplete["ok"] is False
    assert incomplete["error"] == "refund_evidence_incomplete"

    accepted = tasks.transition_task(
        task["task_id"], "ACCEPTED", "reviewer-1", "MANAGER",
        assignee_id="reviewer-1",
    )
    assert accepted["ok"] is True
    started = tasks.transition_task(
        task["task_id"], "IN_PROGRESS", "reviewer-1", "MANAGER"
    )
    assert started["ok"] is True
    completed = tasks.transition_task(
        task["task_id"], "COMPLETED", "reviewer-1", "MANAGER",
        result_summary="新证据经核验，维持原拒绝结论",
        result_evidence={
            "appeal_id": appeal["appeal_id"],
            "reviewer_id": "reviewer-1",
            "review_decision": "REJECT",
            "review_note": "凭证无法证明订单政策存在例外",
            "evidence_assessment": [{
                "reference": "receipt-2",
                "verification_status": "VERIFIED",
                "conclusion": "不支持退款例外",
            }],
            "next_action": "MAINTAIN_REJECTION",
        },
    )
    assert completed["ok"] is True
    assert tickets.get_ticket(ticket["ticket_id"], staff=True)["ticket"]["status"] == "CANCELLED"
