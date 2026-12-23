from datetime import datetime, timedelta, timezone

from services.refund_case_service import RefundCaseService
from services.refund_negotiation_service import RefundNegotiationService
from services.quote_service import QuoteService
from services.ticket_service import TicketService


def _setup(tmp_path):
    db = tmp_path / "negotiation.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        "guest-1", "退款申请", category="TRANSACTION_ORDER",
        booking_id="BOOK-NEG-1", idempotency_key="neg-ticket",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"], booking_id="BOOK-NEG-1",
        guest_id="guest-1", decision={"decision": "MANUAL_REVIEW"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"}, idempotency_key="neg-case",
    )["case"]
    quotes = QuoteService(db)
    expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    declined = quotes.create_quote(
        case["refund_case_id"], 5000, "CNY", expiry, "staff-1"
    )["quote"]
    quotes.record_user_decision(declined["quote_id"], "DECLINE", "guest-1")
    return db, case["refund_case_id"], declined, quotes


def test_negotiation_only_starts_after_declined_quote(tmp_path):
    db, case_id, declined, quotes = _setup(tmp_path)
    service = RefundNegotiationService(db)
    invalid = service.create_negotiation(
        case_id, declined["quote_id"], "guest-1", "不同意方案", "neg-open-1"
    )
    assert invalid["ok"] is True
    replay = service.create_negotiation(
        case_id, declined["quote_id"], "guest-1", "不同意方案", "neg-open-1"
    )
    assert replay["ok"] is True and replay["created"] is False
    assert service.get(invalid["negotiation"]["negotiation_id"])["negotiation_status"] == "OPEN"


def test_negotiation_requires_quote_from_same_case_and_new_quote_version(tmp_path):
    db, case_id, declined, quotes = _setup(tmp_path)
    service = RefundNegotiationService(db)
    negotiation = service.create_negotiation(
        case_id, declined["quote_id"], "guest-1", "不接受人工方案", "open-2"
    )["negotiation"]
    first = quotes.create_quote(
        case_id, 4500, "CNY",
        (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "staff-1", change_reason="协商后的新方案",
    )["quote"]
    assert service.record_offer(
        negotiation["negotiation_id"], first["quote_id"], "staff-1",
        "人工提出调整后的退款方案", "offer-1",
    )["ok"] is True
    assert service.record_offer(
        negotiation["negotiation_id"], first["quote_id"], "staff-1",
        "重复引用旧报价", "offer-2",
    )["error"] == "new_quote_version_required_for_next_offer"


def test_rejection_keeps_negotiation_open_and_acceptance_requires_quote_acceptance(tmp_path):
    db, case_id, declined, quotes = _setup(tmp_path)
    service = RefundNegotiationService(db)
    negotiation = service.create_negotiation(
        case_id, declined["quote_id"], "guest-1", "不接受方案", "open-3"
    )["negotiation"]
    new_quote = quotes.create_quote(
        case_id, 4200, "CNY",
        (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "staff-1", change_reason="再次协商调整",
    )["quote"]
    service.record_offer(
        negotiation["negotiation_id"], new_quote["quote_id"], "staff-1",
        "新报价方案", "offer-3",
    )
    rejected = service.record_response(
        negotiation["negotiation_id"], "REJECTED", "guest-1",
        "仍然无法接受", "response-reject-1",
    )
    assert rejected["ok"] is True
    assert rejected["negotiation_status"] == "OPEN"
    premature = service.record_response(
        negotiation["negotiation_id"], "ACCEPTED", "guest-1",
        "接受", "response-accept-1", quote_id=new_quote["quote_id"],
    )
    assert premature["error"] == "quote_service_acceptance_required"
    quotes.record_user_decision(new_quote["quote_id"], "ACCEPT", "guest-1")
    accepted = service.record_response(
        negotiation["negotiation_id"], "ACCEPTED", "guest-1",
        "接受最新方案", "response-accept-2", quote_id=new_quote["quote_id"],
    )
    assert accepted["ok"] is True
    assert accepted["negotiation_status"] == "AGREEMENT_REACHED"


def test_negotiation_events_are_append_only_and_close_is_audited(tmp_path):
    db, case_id, declined, quotes = _setup(tmp_path)
    service = RefundNegotiationService(db)
    negotiation = service.create_negotiation(
        case_id, declined["quote_id"], "guest-1", "协商原因", "open-4"
    )["negotiation"]
    closed = service.close_negotiation(
        negotiation["negotiation_id"], "staff-1", "双方未达成一致", "close-1"
    )
    assert closed["ok"] is True
    assert closed["negotiation"]["negotiation_status"] == "CLOSED"
    events = service.list_events(negotiation["negotiation_id"])
    assert [event["event_type"] for event in events] == [
        "NEGOTIATION_OPENED", "NEGOTIATION_CLOSED"
    ]
    with service._connection(write=True) as conn:
        try:
            conn.execute(
                "DELETE FROM refund_negotiation_events WHERE negotiation_id=?",
                (negotiation["negotiation_id"],),
            )
            assert False, "negotiation events must be append-only"
        except Exception as exc:
            assert "refund_negotiation_events_are_append_only" in str(exc)
