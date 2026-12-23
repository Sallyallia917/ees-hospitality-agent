from datetime import datetime, timedelta, timezone

from services.refund_case_service import RefundCaseService
from services.quote_service import QuoteService
from services.refund_execution_service import RefundExecutionService
from services.ticket_service import TicketService


def _services(tmp_path):
    db = tmp_path / "execution.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        "guest-1", "退款申请", category="TRANSACTION_ORDER",
        booking_id="BOOK-EXEC-1", idempotency_key="execution-ticket-1",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"], booking_id="BOOK-EXEC-1",
        guest_id="guest-1", decision={"decision": "FULL_REFUND"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"},
        idempotency_key="execution-case-1",
    )["case"]
    quotes = QuoteService(db)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    quote = quotes.create_quote(
        case["refund_case_id"], 8000, "CNY", expires, "reviewer-1"
    )["quote"]
    accepted = quotes.record_user_decision(quote["quote_id"], "ACCEPT", "guest-1")
    assert accepted["ok"] is True
    return RefundExecutionService(db), quote


def test_execution_attempt_requires_accepted_quote_and_is_idempotent(tmp_path):
    service, quote = _services(tmp_path)
    first = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-idem-1"
    )
    assert first["ok"] is True
    assert first["execution"]["execution_status"] == "NOT_SUBMITTED"
    replay = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-idem-1"
    )
    assert replay["ok"] is True
    assert replay["created"] is False
    assert replay["execution"]["execution_id"] == first["execution"]["execution_id"]


def test_only_not_submitted_execution_can_be_cancelled(tmp_path):
    service, quote = _services(tmp_path)
    execution = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-cancel-1"
    )["execution"]
    cancelled = service.transition(
        execution["execution_id"], "CANCELLED", "guest-1"
    )
    assert cancelled["ok"] is True
    assert cancelled["execution"]["execution_status"] == "CANCELLED"


def test_unknown_execution_cannot_be_cancelled_or_blindly_retried(tmp_path):
    service, quote = _services(tmp_path)
    execution = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-unknown-1"
    )["execution"]
    service.transition(execution["execution_id"], "SUBMITTING", "finance-1")
    unknown = service.transition(execution["execution_id"], "UNKNOWN", "system")
    assert unknown["ok"] is True
    cancel = service.transition(execution["execution_id"], "CANCELLED", "guest-1")
    assert cancel["ok"] is False
    assert cancel["error"] == "invalid_execution_transition"
    retry = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-unknown-retry"
    )
    assert retry["ok"] is False
    assert retry["error"] == "active_execution_exists"


def test_failed_attempt_is_preserved_and_new_attempt_requires_new_key(tmp_path):
    service, quote = _services(tmp_path)
    first = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-fail-1"
    )["execution"]
    service.transition(first["execution_id"], "SUBMITTING", "finance-1")
    failed = service.transition(
        first["execution_id"], "FAILED", "gateway-simulator",
        result_snapshot={"failure_code": "SIMULATED_DECLINE"},
    )
    assert failed["ok"] is True
    second = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-fail-2"
    )
    assert second["ok"] is True
    assert second["execution"]["attempt_no"] == 2
    assert len(service.list_by_case(first["refund_case_id"])) == 2


def test_success_requires_receipt_and_unknown_reconciliation_evidence(tmp_path):
    service, quote = _services(tmp_path)
    execution = service.create_attempt(
        quote["quote_id"], "finance-1", "refund-exec-success-1"
    )["execution"]
    service.transition(execution["execution_id"], "SUBMITTING", "finance-1")
    unknown = service.transition(execution["execution_id"], "UNKNOWN", "system")
    assert unknown["ok"] is True
    missing = service.transition(
        execution["execution_id"], "SUCCEEDED", "finance-1"
    )
    assert missing["ok"] is False
    assert missing["error"] == "success_receipt_required"
    success = service.transition(
        execution["execution_id"], "SUCCEEDED", "reconciler",
        result_snapshot={"receipt_reference": "SIM-RECEIPT-001"},
    )
    assert success["ok"] is True
    assert success["execution"]["execution_status"] == "SUCCEEDED"
    events = service.list_events(execution["execution_id"])
    assert [event["event_type"] for event in events] == [
        "EXECUTION_CREATED", "EXECUTION_SUBMITTING",
        "EXECUTION_UNKNOWN", "EXECUTION_SUCCEEDED"
    ]
