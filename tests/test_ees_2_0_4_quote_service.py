from datetime import datetime, timedelta, timezone

from services.refund_case_service import RefundCaseService
from services.quote_service import QuoteService
from services.ticket_service import TicketService


def _quote_service(tmp_path):
    db = tmp_path / "quotes.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        "guest-1", "退款申请", category="TRANSACTION_ORDER",
        booking_id="BOOK-QUOTE-1", idempotency_key="quote-ticket-1",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"], booking_id="BOOK-QUOTE-1",
        guest_id="guest-1", decision={"decision": "FULL_REFUND"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"},
        idempotency_key="quote-case-1",
    )["case"]
    return QuoteService(db), case["refund_case_id"]


def _expiry(hours=1):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def test_quote_is_persisted_as_immutable_version_and_acceptance_is_audited(tmp_path):
    service, case_id = _quote_service(tmp_path)
    created = service.create_quote(
        case_id, 8500, "CNY", _expiry(), "system",
        penalty_amount_cents=1500,
        terms={"refund_method": "original_payment"},
        calculation_snapshot={"paid_amount_cents": 10000},
        policy_snapshot_id="SNAP-1", rule_version="refund-v1",
    )
    assert created["ok"] is True
    quote = created["quote"]
    assert quote["quote_version"] == 1
    assert quote["quote_status"] == "PRESENTED"
    accepted = service.record_user_decision(
        quote["quote_id"], "ACCEPT", "guest-1"
    )
    assert accepted["ok"] is True
    assert accepted["quote"]["quote_status"] == "ACCEPTED"
    assert [e["event_type"] for e in service.list_events(quote["quote_id"])] == [
        "QUOTE_PRESENTED", "QUOTE_ACCEPTED"
    ]


def test_quote_expiry_does_not_create_new_quote_or_recalculate(tmp_path):
    service, case_id = _quote_service(tmp_path)
    created = service.create_quote(case_id, 8000, "CNY", _expiry(-1), "system")
    # An already-expired quote cannot be newly presented.
    assert created["ok"] is False
    assert created["error"] == "quote_expiry_must_be_future"

    short_expiry = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    valid = service.create_quote(case_id, 8000, "CNY", short_expiry, "system")["quote"]
    after_expiry = (
        datetime.fromisoformat(valid["expires_at"]) + timedelta(seconds=1)
    ).isoformat()
    expired = service.expire_due_quotes(now=after_expiry)
    assert expired["count"] == 1
    assert service.get_quote(valid["quote_id"])["quote_status"] == "EXPIRED"
    assert [e["event_type"] for e in service.list_events(valid["quote_id"])] == [
        "QUOTE_PRESENTED", "QUOTE_EXPIRED"
    ]
    assert len(service.list_by_case(case_id)) == 1


def test_quote_acceptance_after_expiry_is_rejected_and_expiry_is_recorded(tmp_path):
    service, case_id = _quote_service(tmp_path)
    quote = service.create_quote(case_id, 8000, "CNY", _expiry(), "system")["quote"]
    after_expiry = (
        datetime.fromisoformat(quote["expires_at"]) + timedelta(seconds=1)
    ).isoformat()
    result = service.record_user_decision(
        quote["quote_id"], "ACCEPT", "guest-1", occurred_at=after_expiry
    )
    assert result["ok"] is False
    assert result["error"] == "quote_expired"
    assert service.get_quote(quote["quote_id"])["quote_status"] == "EXPIRED"
    assert [e["event_type"] for e in service.list_events(quote["quote_id"])] == [
        "QUOTE_PRESENTED", "QUOTE_EXPIRED"
    ]
    assert len(service.list_by_case(case_id)) == 1


def test_material_quote_change_supersedes_previous_and_requires_new_reason(tmp_path):
    service, case_id = _quote_service(tmp_path)
    first = service.create_quote(case_id, 8000, "CNY", _expiry(), "system")["quote"]
    accepted = service.record_user_decision(first["quote_id"], "ACCEPT", "guest-1")
    assert accepted["ok"] is True

    missing_reason = service.create_quote(case_id, 7500, "CNY", _expiry(), "reviewer-1")
    assert missing_reason["ok"] is False
    assert missing_reason["error"] == "quote_change_reason_required"

    second = service.create_quote(
        case_id, 7500, "CNY", _expiry(), "reviewer-1",
        change_reason="人工复核后调整退款金额",
        calculation_snapshot={"approved_by": "reviewer-1"},
    )
    assert second["ok"] is True
    assert second["quote"]["quote_version"] == 2
    assert second["quote"]["quote_status"] == "PRESENTED"
    assert service.get_quote(first["quote_id"])["quote_status"] == "SUPERSEDED"
    assert [e["event_type"] for e in service.list_events(first["quote_id"])] == [
        "QUOTE_PRESENTED", "QUOTE_ACCEPTED", "QUOTE_SUPERSEDED"
    ]


def test_quote_financial_terms_cannot_be_updated_and_events_are_append_only(tmp_path):
    service, case_id = _quote_service(tmp_path)
    quote = service.create_quote(case_id, 8000, "CNY", _expiry(), "system")["quote"]
    with service._connection(write=True) as conn:
        try:
            conn.execute(
                "UPDATE refund_quotes SET amount_cents=1 WHERE quote_id=?",
                (quote["quote_id"],),
            )
            assert False, "financial terms must be immutable"
        except Exception as exc:
            assert "refund_quote_terms_are_immutable" in str(exc)
        try:
            conn.execute(
                "DELETE FROM refund_quote_events WHERE quote_id=?",
                (quote["quote_id"],),
            )
            assert False, "quote events must be append-only"
        except Exception as exc:
            assert "refund_quote_events_are_append_only" in str(exc)
