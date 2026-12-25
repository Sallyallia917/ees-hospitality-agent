from datetime import datetime, timedelta, timezone

from services.conversation_orchestrator import ConversationOrchestrator
from services.identity import Principal
from services.quote_service import QuoteService
from services.refund_appeal_service import RefundAppealService
from services.refund_case_service import RefundCaseService
from services.refund_conversation_handler import RefundConversationHandler
from services.refund_negotiation_service import RefundNegotiationService
from services.refund_followup_task_coordinator import RefundFollowupTaskCoordinator
from services.task_service import TaskService
from services.ticket_service import TicketService


def _setup(tmp_path, rejected=True, declined_quote=True):
    db = tmp_path / "refund-conversation.sqlite3"
    tickets = TicketService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        guest_id="guest-owner",
        description="退款申请",
        category="TRANSACTION_ORDER",
        booking_id="BOOK-CONV-1",
        idempotency_key="conversation-ticket",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"],
        booking_id="BOOK-CONV-1",
        guest_id="guest-owner",
        decision={"decision": "MANUAL_REVIEW"},
        booking_snapshot={"paid_amount_cents": 10000},
        policy_snapshot={"policy_id": "POLICY-1"},
        idempotency_key="conversation-case",
    )["case"]
    if rejected:
        assert cases.update_status(
            case["refund_case_id"], "REJECTED", "staff-1", "人工复核后拒绝"
        )["ok"]
    quotes = QuoteService(db)
    expiry = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    quote = quotes.create_quote(
        case["refund_case_id"], 5000, "CNY", expiry, "staff-1"
    )["quote"]
    if declined_quote:
        assert quotes.record_user_decision(
            quote["quote_id"], "DECLINE", "guest-owner"
        )["ok"]
    appeals = RefundAppealService(db)
    negotiations = RefundNegotiationService(db)
    tasks = TaskService(db)
    coordinator = RefundFollowupTaskCoordinator(tasks, cases, appeals, negotiations)
    handler = RefundConversationHandler(cases, quotes, appeals, negotiations, coordinator)
    owner = Principal(
        principal_id="principal-owner",
        customer_id="guest-owner",
        auth_method="demo_pin",
        authenticated_at=datetime.now(timezone.utc).isoformat(),
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
    )
    context = {"active_refund_case_id": case["refund_case_id"]}
    return {
        "db": db, "tickets": tickets, "cases": cases, "quotes": quotes,
        "appeals": appeals, "negotiations": negotiations, "tasks": tasks,
        "handler": handler,
        "case": case, "quote": quote, "owner": owner, "context": context,
    }


def test_orchestrator_routes_owner_appeal_into_appeal_service(tmp_path):
    setup = _setup(tmp_path)
    orchestrator = ConversationOrchestrator(
        booking_service=object(),
        ticket_service=setup["tickets"],
        refund_followup_handler=setup["handler"],
    )
    result = orchestrator.handle_booking_query(
        "我补充一项此前没有说明的新事实，申请申诉复核。",
        principal=setup["owner"],
        context=setup["context"],
    )
    assert result["handled"] is True
    assert result["status"] == "appeal_submitted"
    appeals = setup["appeals"].list_by_case(setup["case"]["refund_case_id"])
    assert len(appeals) == 1
    assert appeals[0]["evidence"][0]["verification_status"] == "UNVERIFIED"
    followup_tasks = setup["tasks"].list_tasks(refund_case_id=setup["case"]["refund_case_id"])
    assert len(followup_tasks) == 1
    assert followup_tasks[0]["task_type"] == "REFUND_APPEAL_REVIEW"


def test_appeal_requires_rejected_case_and_rejects_duplicate_new_facts(tmp_path):
    setup = _setup(tmp_path, rejected=False)
    blocked = setup["handler"].handle(
        "我有新事实，申请申诉。", setup["owner"], setup["context"]
    )
    assert blocked["status"] == "appeal_not_available"

    setup = _setup(tmp_path / "second", rejected=True)
    first = setup["handler"].handle(
        "新增事实：预订页面显示的政策与实际确认页面不同。申请申诉。",
        setup["owner"], setup["context"],
    )
    assert first["status"] == "appeal_submitted"
    replay = setup["handler"].handle(
        "新增事实：预订页面显示的政策与实际确认页面不同。申请申诉。",
        setup["owner"], setup["context"],
    )
    assert replay["status"] == "appeal_submitted"
    assert replay["data"]["created"] is False
    assert len(setup["appeals"].list_by_case(setup["case"]["refund_case_id"])) == 1


def test_appeal_and_negotiation_are_owner_scoped(tmp_path):
    setup = _setup(tmp_path)
    other = Principal(
        principal_id="principal-other",
        customer_id="guest-other",
        auth_method="demo_pin",
        authenticated_at=datetime.now(timezone.utc).isoformat(),
        expires_at=(datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
    )
    result = setup["handler"].handle(
        "我有新证据，申请申诉。", other, setup["context"]
    )
    assert result["status"] == "not_found"
    assert setup["appeals"].list_by_case(setup["case"]["refund_case_id"]) == []


def test_negotiation_starts_from_latest_declined_quote_and_records_guest_counterproposal(tmp_path):
    setup = _setup(tmp_path, rejected=False, declined_quote=True)
    result = setup["handler"].handle(
        "我不接受人工方案，希望继续协商，退款金额希望提高。",
        setup["owner"], setup["context"],
    )
    assert result["status"] == "negotiation_started"
    events = setup["negotiations"].list_events(
        result["data"]["negotiation"]["negotiation_id"]
    )
    assert [event["event_type"] for event in events] == [
        "NEGOTIATION_OPENED", "USER_COUNTER_PROPOSED"
    ]
    followup_tasks = setup["tasks"].list_tasks(refund_case_id=setup["case"]["refund_case_id"])
    assert len(followup_tasks) == 1
    assert followup_tasks[0]["task_type"] == "REFUND_NEGOTIATION_RESPONSE"


def test_negotiation_requires_declined_quote(tmp_path):
    setup = _setup(tmp_path, rejected=False, declined_quote=False)
    result = setup["handler"].handle(
        "我不同意人工方案，想继续协商。",
        setup["owner"], setup["context"],
    )
    assert result["status"] == "negotiation_not_available"
    assert setup["negotiations"].list_by_case(setup["case"]["refund_case_id"]) == []
