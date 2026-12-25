from services.refund_case_service import RefundCaseService
from services.refund_appeal_service import RefundAppealService
from services.ticket_service import TicketService


def _appeal_service(tmp_path):
    db = tmp_path / "appeals.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        "guest-1", "退款申请", category="TRANSACTION_ORDER",
        booking_id="BOOK-APPEAL-1", idempotency_key="appeal-ticket-1",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"], booking_id="BOOK-APPEAL-1",
        guest_id="guest-1", decision={"decision": "MANUAL_REVIEW"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"},
        idempotency_key="appeal-case-1",
    )["case"]
    cases.update_status(case["refund_case_id"], "REJECTED", "reviewer-1",
                        note="首次审核不符合例外退款条件")
    return RefundAppealService(db), case["refund_case_id"]


def test_appeal_requires_rejected_case_and_new_evidence(tmp_path):
    service, case_id = _appeal_service(tmp_path)
    first = service.create_appeal(
        case_id, "guest-1", "补充证明", [{"type": "receipt", "id": "E-1"}],
        facts={"merchant_ack": "2026-12-20"}, idempotency_key="appeal-1",
    )
    assert first["ok"] is True
    replay = service.create_appeal(
        case_id, "guest-1", "补充证明", [{"type": "receipt", "id": "E-1"}],
        facts={"merchant_ack": "2026-12-20"}, idempotency_key="appeal-1",
    )
    assert replay["ok"] is True and replay["created"] is False
    same_evidence_new_key = service.create_appeal(
        case_id, "guest-1", "再次申请", [{"type": "receipt", "id": "E-1"}],
        facts={"merchant_ack": "2026-12-20"}, idempotency_key="appeal-2",
    )
    assert same_evidence_new_key["ok"] is False
    assert same_evidence_new_key["error"] == "new_evidence_or_facts_required"


def test_appeals_are_independent_and_each_requires_new_evidence(tmp_path):
    service, case_id = _appeal_service(tmp_path)
    first = service.create_appeal(
        case_id, "guest-1", "补充凭证", [{"type": "photo", "id": "P-1"}],
        idempotency_key="appeal-first",
    )["appeal"]
    service.review_appeal(
        first["appeal_id"], "REJECT", "reviewer-1", "证据不足",
        evidence_assessment=[{"reference": "P-1", "verification_status": "VERIFIED"}],
    )
    second = service.create_appeal(
        case_id, "guest-1", "新增商家确认", [{"type": "message", "id": "M-2"}],
        facts={"merchant_confirmed": True}, idempotency_key="appeal-second",
    )
    assert second["ok"] is True
    assert second["appeal"]["appeal_no"] == 2
    assert len(service.list_by_case(case_id)) == 2


def test_active_appeal_blocks_duplicate_parallel_appeal(tmp_path):
    service, case_id = _appeal_service(tmp_path)
    service.create_appeal(
        case_id, "guest-1", "新增证据", [{"type": "photo", "id": "P-1"}],
        idempotency_key="appeal-active-1",
    )
    result = service.create_appeal(
        case_id, "guest-1", "另一项证据", [{"type": "message", "id": "M-1"}],
        idempotency_key="appeal-active-2",
    )
    assert result["ok"] is False
    assert result["error"] == "active_appeal_exists"


def test_appeal_review_requires_actor_and_reason_and_is_audited(tmp_path):
    service, case_id = _appeal_service(tmp_path)
    appeal = service.create_appeal(
        case_id, "guest-1", "补充事实", [{"type": "document", "id": "D-1"}],
        idempotency_key="appeal-review-1",
    )["appeal"]
    missing_note = service.review_appeal(appeal["appeal_id"], "APPROVE", "reviewer-1")
    assert missing_note["ok"] is False
    result = service.review_appeal(
        appeal["appeal_id"], "APPROVE", "reviewer-1", "新证据足以支持例外处理",
        evidence_assessment=[{"reference": "D-1", "verification_status": "VERIFIED"}],
    )
    assert result["ok"] is True
    assert result["appeal"]["appeal_status"] == "APPROVED"
    assert [e["event_type"] for e in service.list_events(appeal["appeal_id"])] == [
        "APPEAL_SUBMITTED", "APPEAL_APPROVED"
    ]


def test_appeal_submission_and_events_are_immutable(tmp_path):
    service, case_id = _appeal_service(tmp_path)
    appeal = service.create_appeal(
        case_id, "guest-1", "补充证据", [{"type": "document", "id": "D-1"}],
        idempotency_key="appeal-immutable-1",
    )["appeal"]
    with service._connection(write=True) as conn:
        try:
            conn.execute(
                "UPDATE refund_appeals SET appeal_reason='rewritten' WHERE appeal_id=?",
                (appeal["appeal_id"],),
            )
            assert False, "appeal submission must be immutable"
        except Exception as exc:
            assert "refund_appeal_submission_is_immutable" in str(exc)
        try:
            conn.execute(
                "DELETE FROM refund_appeal_events WHERE appeal_id=?",
                (appeal["appeal_id"],),
            )
            assert False, "appeal events must be append-only"
        except Exception as exc:
            assert "refund_appeal_events_are_append_only" in str(exc)
