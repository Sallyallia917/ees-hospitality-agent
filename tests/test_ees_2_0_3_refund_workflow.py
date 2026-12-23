from services.refund_case_service import RefundCaseService
from services.refund_policy_evaluator import evaluate_refund
from services.service_workflow import ServiceWorkflow
from services.task_service import TaskService
from services.ticket_service import TicketService


POLICY = {
    "policy_id": "POLICY-REFUND-001-V1",
    "version": 1,
    "timezone": "Asia/Shanghai",
    "windows": [
        {
            "min_hours_before_checkin_exclusive": 168,
            "max_hours_before_checkin_inclusive": None,
            "fee_type": "none",
            "fee_rate": 0,
            "label": "超过168小时免费取消",
        },
        {
            "min_hours_before_checkin_exclusive": 72,
            "max_hours_before_checkin_inclusive": 168,
            "fee_type": "percentage",
            "fee_rate": 0.30,
            "label": "72至168小时收取30%",
        },
        {
            "min_hours_before_checkin_exclusive": None,
            "max_hours_before_checkin_inclusive": 72,
            "fee_type": "non_refundable",
            "fee_rate": None,
            "label": "72小时内不可取消",
        },
    ],
}


def booking(check_in, paid=128000, refunded=0):
    return {
        "booking_id": "DEMO-BOOKING-3001",
        "booking_status": "confirmed",
        "check_in": check_in,
        "paid_amount_cents": paid,
        "already_refunded_amount_cents": refunded,
        "currency": "CNY",
    }


def test_refund_policy_full_refund_uses_order_time_snapshot():
    result = evaluate_refund(
        booking("2027-01-10T15:00:00+08:00"),
        POLICY,
        "2026-12-20T15:00:00+08:00",
        POLICY,
    )
    assert result["decision"] == "FULL_REFUND"
    assert result["refundable_amount_cents"] == 128000
    assert result["penalty_amount_cents"] == 0
    assert result["policy_source"] == "ORDER_TIME_SNAPSHOT"


def test_refund_policy_partial_refund_calculates_cents():
    result = evaluate_refund(
        booking("2026-12-20T15:00:00+08:00", paid=200000),
        POLICY,
        "2026-12-15T15:00:00+08:00",
        POLICY,
    )
    assert result["decision"] == "PARTIAL_REFUND"
    assert result["penalty_amount_cents"] == 60000
    assert result["refundable_amount_cents"] == 140000


def test_refund_policy_non_refundable_window():
    result = evaluate_refund(
        booking("2026-12-15T15:00:00+08:00", paid=99000),
        POLICY,
        "2026-12-13T15:00:00+08:00",
        POLICY,
    )
    assert result["decision"] == "NON_REFUNDABLE"
    assert result["refundable_amount_cents"] == 0
    assert result["penalty_amount_cents"] == 99000


def test_missing_order_policy_snapshot_requires_manual_review_after_checkin():
    result = evaluate_refund(
        {
            "booking_id": "DEMO-BOOKING-2001",
            "booking_status": "confirmed",
            "check_in": "2026-12-05T15:00:00+08:00",
        },
        {},
        "2026-12-14T09:00:00+08:00",
        None,
    )
    assert result["decision"] == "MANUAL_REVIEW"
    assert result["reason_code"] == "ORDER_POLICY_SNAPSHOT_MISSING"
    assert result["refundable_amount_cents"] is None


def test_passed_checkin_eligibility_is_determined_by_historical_policy():
    post_checkin_policy = {
        **POLICY,
        "windows": [{
            "min_hours_before_checkin_exclusive": None,
            "max_hours_before_checkin_inclusive": None,
            "fee_type": "none",
            "fee_rate": 0,
            "label": "订单历史政策允许入住后全额退款",
        }],
    }
    result = evaluate_refund(
        booking("2026-12-05T15:00:00+08:00", paid=50000),
        post_checkin_policy,
        "2026-12-14T09:00:00+08:00",
        post_checkin_policy,
    )
    assert result["decision"] == "FULL_REFUND"
    assert result["refundable_amount_cents"] == 50000
    assert result["penalty_amount_cents"] == 0
    assert result["policy_source"] == "ORDER_TIME_SNAPSHOT"


def test_missing_order_time_snapshot_requires_manual_review_even_if_current_policy_exists():
    result = evaluate_refund(
        booking("2027-01-10T15:00:00+08:00"),
        POLICY,
        "2026-12-20T15:00:00+08:00",
        None,
    )
    assert result["decision"] == "MANUAL_REVIEW"
    assert result["reason_code"] == "ORDER_POLICY_SNAPSHOT_MISSING"
    assert result["refundable_amount_cents"] is None


def test_current_policy_timezone_cannot_replace_missing_snapshot_timezone():
    snapshot = {**POLICY, "timezone": None}
    result = evaluate_refund(
        booking("2027-01-10T15:00:00+08:00"),
        POLICY,
        "2026-12-20T15:00:00+08:00",
        snapshot,
    )
    assert result["decision"] == "MANUAL_REVIEW"
    assert result["reason_code"] == "POLICY_OR_INPUT_INVALID"


def test_invalid_refund_history_requires_manual_review():
    result = evaluate_refund(
        booking("2027-01-10T15:00:00+08:00", paid=10000, refunded=12000),
        POLICY,
        "2026-12-20T15:00:00+08:00",
        POLICY,
    )
    assert result["decision"] == "MANUAL_REVIEW"
    assert result["reason_code"] == "INVALID_REFUND_HISTORY"


def _refund_services(tmp_path, task_type="REFUND_VERIFICATION"):
    db = tmp_path / "refund.sqlite3"
    tickets = TicketService(db)
    tasks = TaskService(db)
    cases = RefundCaseService(db)
    ticket_result = tickets.create_ticket(
        "guest-1",
        "住客确认申请取消退款",
        category="TRANSACTION_ORDER",
        booking_id="BOOK-REFUND-1",
        idempotency_key="refund-ticket-1",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )
    ticket_id = ticket_result["ticket"]["ticket_id"]
    case = cases.create_case(
        ticket_id=ticket_id,
        booking_id="BOOK-REFUND-1",
        guest_id="guest-1",
        decision={"decision": "FULL_REFUND"},
        booking_snapshot={"paid_amount_cents": 128000, "already_refunded_amount_cents": 0, "currency": "CNY"},
        policy_snapshot=POLICY,
    )["case"]
    task = tasks.create_task(
        ticket_id=ticket_id,
        task_type=task_type,
        department="FINANCE" if task_type == "REFUND_VERIFICATION" else "FRONT_DESK",
        title="退款核验" if task_type == "REFUND_VERIFICATION" else "政策核验",
        idempotency_key="refund-task-1",
    )["task"]
    return tickets, tasks, cases, ticket_id, case, task


def test_refund_verification_task_cannot_complete_without_structured_evidence(tmp_path):
    _, tasks, _, _, _, task = _refund_services(tmp_path)
    tasks.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FINANCE")
    tasks.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FINANCE")

    result = tasks.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FINANCE",
        result_summary="退款已核验",
    )
    assert result["ok"] is False
    assert result["error"] == "refund_evidence_incomplete"
    assert "paid_amount_cents" in result["missing_fields"]


def test_refund_verification_rejects_amounts_exceeding_paid_balance(tmp_path):
    _, tasks, _, _, _, task = _refund_services(tmp_path)
    tasks.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FINANCE")
    tasks.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FINANCE")
    evidence = {
        "paid_amount_cents": 10000,
        "already_refunded_amount_cents": 2000,
        "refundable_amount_cents": 9000,
        "currency": "CNY",
        "verification_reference": "PAYMENT-VERIFY-001",
        "conclusion": "核验完成",
    }
    result = tasks.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FINANCE",
        result_summary="已核验",
        result_evidence=evidence,
    )
    assert result["ok"] is False
    assert result["error"] == "refund_amount_evidence_invalid"


def test_refund_case_status_is_audited_and_append_only(tmp_path):
    _, _, cases, _, case, _ = _refund_services(tmp_path)
    result = cases.update_status(
        case["refund_case_id"],
        "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION",
        actor_id="staff-1",
        note="核验完成，等待人工确认",
    )
    assert result["ok"] is True
    assert result["case"]["refund_status"] == "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION"
    events = cases.list_events(case["refund_case_id"])
    assert [event["event_type"] for event in events] == [
        "REFUND_CASE_CREATED", "REFUND_CASE_STATUS_CHANGED"
    ]


def test_service_workflow_syncs_refund_case_after_task_completion(tmp_path):
    tickets, tasks, cases, ticket_id, case, task = _refund_services(tmp_path)
    workflow = ServiceWorkflow(tickets, tasks, cases)
    workflow.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FINANCE")
    workflow.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FINANCE")

    evidence = {
        "paid_amount_cents": 128000,
        "already_refunded_amount_cents": 0,
        "refundable_amount_cents": 128000,
        "currency": "CNY",
        "verification_reference": "PAYMENT-VERIFY-001",
        "conclusion": "符合演示订单政策，建议全额退款，等待人工确认",
    }
    result = workflow.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FINANCE",
        result_summary="退款资格和金额已核验，等待人工确认",
        result_evidence=evidence,
    )
    assert result["ok"] is True
    assert result["refund_case_sync"]["ok"] is True
    updated_case = cases.get_by_ticket(ticket_id)
    assert updated_case["refund_status"] == "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION"
    assert updated_case["decision"]["staff_verification"]["refundable_amount_cents"] == 128000
    assert updated_case["decision"]["staff_verification"]["penalty_amount_cents"] == 0
    assert tickets.get_ticket(ticket_id, staff=True)["ticket"]["status"] == "PROCESSING"

def test_refund_policy_review_task_requires_policy_source_evidence(tmp_path):
    _, tasks, _, _, _, task = _refund_services(tmp_path, "REFUND_POLICY_REVIEW")
    tasks.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FRONT_DESK")
    tasks.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FRONT_DESK")

    missing = tasks.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FRONT_DESK",
        result_summary="已查到政策",
    )
    assert missing["ok"] is False
    assert missing["error"] == "refund_evidence_incomplete"

    evidence = {
        "policy_id": "POLICY-REFUND-001-V1",
        "policy_version": "1",
        "source_reference": "ORDER-ARCHIVE-001",
        "conclusion": "订单创建时适用政策已核实",
    }
    completed = tasks.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FRONT_DESK",
        result_summary="政策核验完成",
        result_evidence=evidence,
    )
    assert completed["ok"] is True


def test_guest_booking_detail_does_not_expose_payment_or_order_snapshot():
    from datetime import datetime, timedelta, timezone
    from services.booking_service import BookingService
    from services.identity import Principal

    now = datetime.now(timezone.utc)
    principal = Principal(
        principal_id="DEMO-PRINCIPAL-CUST-001",
        customer_id="CUST-001",
        auth_method="demo_pin",
        authenticated_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=20)).isoformat(),
    )
    service = BookingService()
    public_result = service.get_my_booking(principal, "DEMO-BOOKING-1001")
    serialized = str(public_result["booking"])
    assert "paid_amount_cents" not in serialized
    assert "already_refunded_amount_cents" not in serialized
    assert "cancellation_policy_snapshot" not in serialized
    assert "synthetic_payment_data" not in serialized


def test_internal_refund_booking_lookup_is_owner_authorized_and_separate():
    from datetime import datetime, timedelta, timezone
    from services.booking_service import BookingService
    from services.identity import Principal

    now = datetime.now(timezone.utc)
    owner = Principal(
        principal_id="DEMO-PRINCIPAL-CUST-001",
        customer_id="CUST-001",
        auth_method="demo_pin",
        authenticated_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=20)).isoformat(),
    )
    other = Principal(
        principal_id="DEMO-PRINCIPAL-CUST-002",
        customer_id="CUST-002",
        auth_method="demo_pin",
        authenticated_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=20)).isoformat(),
    )
    service = BookingService()
    allowed = service.get_my_refund_booking(owner, "DEMO-BOOKING-1001")
    denied = service.get_my_refund_booking(other, "DEMO-BOOKING-1001")
    assert allowed["status"] == "ok"
    assert "paid_amount_cents" in allowed["booking"]
    assert "cancellation_policy_snapshot" in allowed["booking"]
    assert denied["status"] == "not_found"
    assert denied["booking"] is None




def test_policy_review_completion_creates_followup_finance_task(tmp_path):
    db = tmp_path / "policy-review.sqlite3"
    tickets = TicketService(db)
    tasks = TaskService(db)
    cases = RefundCaseService(db)
    ticket = tickets.create_ticket(
        "guest-1", "申请退款", category="TRANSACTION_ORDER",
        booking_id="BOOK-POLICY-REVIEW", idempotency_key="policy-review-ticket",
        metadata={"intent": "cancel_or_refund", "issue_type": "CANCELLATION_REFUND"},
    )["ticket"]
    case = cases.create_case(
        ticket_id=ticket["ticket_id"], booking_id="BOOK-POLICY-REVIEW",
        guest_id="guest-1",
        decision={"decision": "MANUAL_REVIEW", "reason_code": "ORDER_POLICY_SNAPSHOT_MISSING"},
        booking_snapshot={"paid_amount_cents": 50000, "already_refunded_amount_cents": 0, "currency": "CNY"},
        policy_snapshot={},
    )["case"]
    task = tasks.create_task(
        ticket_id=ticket["ticket_id"], task_type="REFUND_POLICY_REVIEW",
        department="FRONT_DESK", title="核验下单时政策",
        idempotency_key="policy-review-task",
    )["task"]
    workflow = ServiceWorkflow(tickets, tasks, cases)
    assert workflow.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FRONT_DESK")["ok"]
    assert workflow.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FRONT_DESK")["ok"]
    completed = workflow.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FRONT_DESK",
        result_summary="已从订单档案核实政策版本",
        result_evidence={
            "policy_id": "POLICY-ARCHIVED-01",
            "policy_version": "3",
            "source_reference": "ORDER-ARCHIVE-2026-001",
            "conclusion": "订单创建时适用政策已核实",
        },
    )
    assert completed["ok"] is True
    assert completed["followup_task"]["ok"] is True
    assert completed["followup_task"]["task"]["task_type"] == "REFUND_VERIFICATION"
    updated_case = cases.get_by_ticket(ticket["ticket_id"])
    assert updated_case["refund_status"] == "PENDING_VERIFICATION"
    assert updated_case["decision"]["policy_review"]["source_reference"] == "ORDER-ARCHIVE-2026-001"


def test_refund_verification_evidence_must_match_order_snapshot(tmp_path):
    tickets, tasks, cases, ticket_id, _, task = _refund_services(tmp_path)
    workflow = ServiceWorkflow(tickets, tasks, cases)
    assert workflow.transition_task(task["task_id"], "ACCEPTED", "staff-1", "FINANCE")["ok"]
    assert workflow.transition_task(task["task_id"], "IN_PROGRESS", "staff-1", "FINANCE")["ok"]
    result = workflow.transition_task(
        task["task_id"], "COMPLETED", "staff-1", "FINANCE",
        result_summary="已核验",
        result_evidence={
            "paid_amount_cents": 10000,
            "already_refunded_amount_cents": 0,
            "refundable_amount_cents": 10000,
            "currency": "CNY",
            "verification_reference": "PAYMENT-VERIFY-MISMATCH",
            "conclusion": "金额已核验",
        },
    )
    assert result["ok"] is False
    assert result["error"] == "refund_evidence_does_not_match_order_snapshot"
    assert tasks.get_task(task["task_id"])["status"] == "IN_PROGRESS"


def test_guest_refund_progress_includes_owner_safe_latest_case_summary(tmp_path):
    tickets, tasks, cases, ticket_id, case, task = _refund_services(tmp_path)
    workflow = ServiceWorkflow(tickets, tasks, cases)
    progress = workflow.get_guest_ticket_progress(ticket_id, "guest-1")
    assert progress["ok"] is True
    summary = progress["refund_summary"]
    assert summary["refund_status"] == "PENDING_VERIFICATION"
    assert summary["paid_amount_cents"] == 128000
    assert summary["refundable_amount_cents"] is None
    assert "booking_snapshot" not in str(progress)
    assert "policy_snapshot" not in str(progress)


def test_refund_workflow_creates_task_with_order_amount_and_cancellation_rules(tmp_path):
    from services.refund_workflow import RefundWorkflow

    db = tmp_path / "refund-task-details.sqlite3"
    tickets = TicketService(db)
    tasks = TaskService(db)
    cases = RefundCaseService(db)
    workflow = RefundWorkflow(tickets, tasks, cases)
    booking_data = {
        **booking("2026-12-20T15:00:00+08:00", paid=200000),
        "booking_id": "BOOK-TASK-DETAILS",
        "cancellation_policy_snapshot": POLICY,
    }
    result = workflow.submit_refund_request(
        guest_id="guest-1",
        booking=booking_data,
        policy=POLICY,
        requested_at="2026-12-15T15:00:00+08:00",
        description="住客确认申请退款",
        idempotency_key="refund-task-details",
    )
    assert result["ok"] is True
    task = result["tasks"][0]
    assert task["status"] == "OPEN"
    assert "订单实付：2000.00 CNY" in task["description"]
    assert "预计违约金：600.00 CNY" in task["description"]
    assert "预计可退：1400.00 CNY" in task["description"]
    assert "违约金比例 30%" in task["description"]


def test_refund_workflow_missing_order_snapshot_creates_manual_review_task(tmp_path):
    from services.refund_workflow import RefundWorkflow

    db = tmp_path / "refund-missing-policy.sqlite3"
    tickets = TicketService(db)
    tasks = TaskService(db)
    cases = RefundCaseService(db)
    workflow = RefundWorkflow(tickets, tasks, cases)
    booking_data = {
        **booking("2027-01-10T15:00:00+08:00"),
        "booking_id": "BOOK-MISSING-SNAPSHOT",
        "cancellation_policy_snapshot": None,
    }
    result = workflow.submit_refund_request(
        guest_id="guest-1",
        booking=booking_data,
        policy=POLICY,
        requested_at="2026-12-20T15:00:00+08:00",
        description="缺少下单时政策快照",
        idempotency_key="refund-missing-policy",
        manual_review_reason="测试明确授权转人工核验",
    )
    assert result["ok"] is True
    assert result["decision"]["decision"] == "MANUAL_REVIEW"
    assert result["tasks"][0]["task_type"] == "REFUND_POLICY_REVIEW"
    assert "不得直接采用当前政策推断历史规则" in result["tasks"][0]["description"]


def test_same_canonical_ticket_supports_sequential_refund_applications(tmp_path):
    tickets, tasks, cases, ticket_id, first_case, first_task = _refund_services(tmp_path)
    assert first_case["application_no"] == 1
    assert first_case["parent_refund_case_id"] is None

    rejected = cases.update_status(
        first_case["refund_case_id"], "REJECTED",
        actor_id="reviewer-1", note="首次申请经人工复核后拒绝",
    )
    assert rejected["ok"] is True

    second = cases.create_case(
        ticket_id=ticket_id,
        booking_id="BOOK-REFUND-1",
        guest_id="guest-1",
        decision={"decision": "MANUAL_REVIEW", "reason_code": "NEW_EVIDENCE"},
        booking_snapshot={"paid_amount_cents": 128000, "already_refunded_amount_cents": 0, "currency": "CNY"},
        policy_snapshot=POLICY,
        idempotency_key="guest-1:operation-2",
    )
    assert second["ok"] is True
    assert second["created"] is True
    assert second["case"]["application_no"] == 2
    assert second["case"]["parent_refund_case_id"] == first_case["refund_case_id"]
    assert second["case"]["refund_case_id"] != first_case["refund_case_id"]

    replay = cases.create_case(
        ticket_id=ticket_id,
        booking_id="BOOK-REFUND-1",
        guest_id="guest-1",
        decision={"decision": "MANUAL_REVIEW"},
        booking_snapshot={},
        policy_snapshot={},
        idempotency_key="guest-1:operation-2",
    )
    assert replay["ok"] is True
    assert replay["created"] is False
    assert replay["case"]["refund_case_id"] == second["case"]["refund_case_id"]

    all_cases = cases.list_by_ticket(ticket_id)
    assert [case["application_no"] for case in all_cases] == [1, 2]
    assert cases.get_by_ticket(ticket_id)["refund_case_id"] == second["case"]["refund_case_id"]


def test_new_refund_application_is_blocked_while_previous_case_is_active(tmp_path):
    _, _, cases, ticket_id, first_case, _ = _refund_services(tmp_path)
    result = cases.create_case(
        ticket_id=ticket_id,
        booking_id="BOOK-REFUND-1",
        guest_id="guest-1",
        decision={"decision": "FULL_REFUND"},
        booking_snapshot={},
        policy_snapshot=POLICY,
        idempotency_key="guest-1:premature-second-application",
    )
    assert result["ok"] is False
    assert result["error"] == "active_refund_case_exists"
    assert result["active_refund_case_id"] == first_case["refund_case_id"]
    assert len(cases.list_by_ticket(ticket_id)) == 1



def test_refund_workflow_creates_sequential_cases_and_case_linked_tasks(tmp_path):
    from services.refund_workflow import RefundWorkflow

    db = tmp_path / "refund-sequential-workflow.sqlite3"
    tickets = TicketService(db)
    tasks = TaskService(db)
    cases = RefundCaseService(db)
    workflow = RefundWorkflow(tickets, tasks, cases)
    order_policy = {
        **POLICY,
        "windows": [{
            "min_hours_before_checkin_exclusive": 168,
            "max_hours_before_checkin_inclusive": None,
            "fee_type": "none",
            "fee_rate": 0,
            "label": "免费取消",
        }],
    }
    order = {
        **booking("2027-02-10T15:00:00+08:00"),
        "booking_id": "BOOK-SEQUENTIAL-1",
        "cancellation_policy_snapshot": order_policy,
    }

    first = workflow.submit_refund_request(
        "guest-sequential", order, order_policy,
        "2026-12-23T10:00:00+08:00", "第一次申请退款",
        "sequential-request-1",
    )
    assert first["ok"] is True
    first_case = first["refund_case"]
    first_task = first["tasks"][0]
    assert first_case["application_no"] == 1
    assert first_task["refund_case_id"] == first_case["refund_case_id"]

    rejected = cases.update_status(
        first_case["refund_case_id"], "REJECTED", "staff-1", "首次申请经人工复核拒绝"
    )
    assert rejected["ok"] is True

    second = workflow.submit_refund_request(
        "guest-sequential", order, order_policy,
        "2026-12-23T10:05:00+08:00", "补充事实后再次申请退款",
        "sequential-request-2",
    )
    assert second["ok"] is True
    second_case = second["refund_case"]
    second_task = second["tasks"][0]
    assert second["ticket"]["ticket_id"] == first["ticket"]["ticket_id"]
    assert second_case["application_no"] == 2
    assert second_case["parent_refund_case_id"] == first_case["refund_case_id"]
    assert second_task["refund_case_id"] == second_case["refund_case_id"]
    assert second_task["task_id"] != first_task["task_id"]

    # Completing the second application's task must update the second case,
    # not the first (older) terminal case on the same canonical Ticket.
    service_workflow = ServiceWorkflow(tickets, tasks, cases)
    assert service_workflow.transition_task(
        second_task["task_id"], "ACCEPTED", "staff-2", "FINANCE"
    )["ok"] is True
    assert service_workflow.transition_task(
        second_task["task_id"], "IN_PROGRESS", "staff-2", "FINANCE"
    )["ok"] is True
    completion = service_workflow.transition_task(
        second_task["task_id"], "COMPLETED", "staff-2", "FINANCE",
        result_summary="第二次申请退款核验完成",
        result_evidence={
            "paid_amount_cents": 128000,
            "already_refunded_amount_cents": 0,
            "refundable_amount_cents": 128000,
            "currency": "CNY",
            "verification_reference": "PAYMENT-VERIFY-SECOND",
            "conclusion": "第二次申请核验完成，等待人工确认",
        },
    )
    assert completion["ok"] is True
    assert completion["refund_case_sync"]["ok"] is True
    assert cases.list_by_ticket(first["ticket"]["ticket_id"])[0]["refund_status"] == "REJECTED"
    assert cases.list_by_ticket(first["ticket"]["ticket_id"])[1]["refund_status"] == (
        "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION"
    )

    replay = workflow.submit_refund_request(
        "guest-sequential", order, order_policy,
        "2026-12-23T10:05:00+08:00", "补充事实后再次申请退款",
        "sequential-request-2",
    )
    assert replay["ok"] is True
    assert replay["refund_case"]["refund_case_id"] == second_case["refund_case_id"]
    assert replay["task_created"] is False
    assert len(cases.list_by_ticket(first["ticket"]["ticket_id"])) == 2
    assert len(tasks.list_tasks(ticket_id=first["ticket"]["ticket_id"])) == 2


def test_task_refund_case_link_validates_ticket_ownership_and_keeps_generic_tasks_nullable(tmp_path):
    tickets, tasks, cases, ticket_id, case, _ = _refund_services(tmp_path)
    generic = tasks.create_task(
        ticket_id=ticket_id, task_type="OTHER", department="FRONT_DESK",
        title="普通服务任务", idempotency_key="generic-task-no-refund-case",
    )
    linked = tasks.create_task(
        ticket_id=ticket_id, task_type="REFUND_VERIFICATION", department="FINANCE",
        title="退款核验任务", idempotency_key="linked-refund-task",
        refund_case_id=case["refund_case_id"],
    )
    assert generic["ok"] is True and generic["task"]["refund_case_id"] is None
    assert linked["ok"] is True
    assert linked["task"]["refund_case_id"] == case["refund_case_id"]
    assert tasks.list_tasks(refund_case_id=case["refund_case_id"])[0]["task_id"] == linked["task"]["task_id"]

    other_ticket = tickets.create_ticket(
        "guest-1", "另一订单问题", category="OTHER", booking_id="BOOK-OTHER-1",
        idempotency_key="other-ticket-for-refund-link",
    )["ticket"]
    mismatch = tasks.create_task(
        ticket_id=other_ticket["ticket_id"], task_type="REFUND_VERIFICATION",
        department="FINANCE", title="错误关联", idempotency_key="wrong-refund-case-link",
        refund_case_id=case["refund_case_id"],
    )
    assert mismatch["ok"] is False
    assert mismatch["error"] == "refund_case_ticket_mismatch"
