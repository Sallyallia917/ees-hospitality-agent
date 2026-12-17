"""Refund application workflow: Ticket + RefundCase + first conditional Task."""
from __future__ import annotations
from services.refund_policy_evaluator import evaluate_refund


class RefundWorkflow:
    def __init__(self, ticket_service, task_service, refund_case_service):
        self.ticket_service = ticket_service
        self.task_service = task_service
        self.refund_case_service = refund_case_service

    def submit_refund_request(self, guest_id, booking, policy, requested_at,
                              description, idempotency_key, operation_id=None,
                              manual_review_reason=None, conversation_context=None):
        booking = dict(booking or {})
        policy = dict(policy or {})
        order_snapshot = booking.get("cancellation_policy_snapshot") or {}
        decision = evaluate_refund(
            booking=booking,
            policy=policy,
            requested_at=requested_at,
            order_policy_snapshot=order_snapshot,
        )
        if manual_review_reason:
            decision = {
                **decision,
                "quoted_decision": decision.get("decision"),
                "quoted_refundable_amount_cents": decision.get("refundable_amount_cents"),
                "quoted_penalty_amount_cents": decision.get("penalty_amount_cents"),
                "decision": "MANUAL_REVIEW",
                "reason_code": "GUEST_REQUESTED_MANUAL_REVIEW",
                "reason": "住客对系统退款试算或政策适用结果有异议，已按住客授权转人工复核。",
                "manual_review_reason": str(manual_review_reason),
            }
        elif decision.get("decision") in {"NON_REFUNDABLE", "MANUAL_REVIEW"}:
            return {
                "ok": False,
                "error": "guest_confirmation_required_for_manual_review",
                "decision": decision,
                "details": "不可退款或无法可靠计算的申请不能创建普通退款核验任务；需住客明确同意转人工复核。",
            }
        if decision.get("decision") not in {"FULL_REFUND", "PARTIAL_REFUND", "MANUAL_REVIEW"}:
            return {"ok": False, "error": "unsupported_refund_decision", "decision": decision}
        ticket_result = self.ticket_service.create_ticket(
            guest_id=guest_id,
            booking_id=booking.get("booking_id"),
            category="TRANSACTION_ORDER",
            priority="HIGH",
            description=description,
            idempotency_key=idempotency_key,
            operation_id=operation_id,
            metadata={
                "source": "ai_conversation",
                "intent": "cancel_or_refund",
                "issue_type": "CANCELLATION_REFUND",
                "user_confirmed": True,
                "guest_authorized_human_review": bool(manual_review_reason),
                "conversation_context": conversation_context or {},
                "booking_snapshot": booking,
                "cancellation_policy_snapshot": policy,
                "order_time_policy_snapshot": order_snapshot,
                "refund_decision": decision,
                "requires_human_review": decision["decision"] == "MANUAL_REVIEW",
                "execution_boundary": "no_payment_execution",
                "manual_review_reason": str(manual_review_reason or ""),
            },
        )
        if not ticket_result.get("ok"):
            return {"ok": False, "error": "ticket_creation_failed",
                    "details": ticket_result.get("error")}
        ticket = ticket_result["ticket"]
        ticket_metadata = ticket.get("metadata") or {}
        if ticket_metadata.get("intent") != "cancel_or_refund":
            return {
                "ok": False,
                "error": "existing_ticket_business_flow_conflict",
                "ticket": ticket,
                "details": "该订单已存在其他类型的同类工单；为避免混用业务对象，本次退款申请未挂接到该工单。",
            }
        case_result = self.refund_case_service.create_case(
            ticket_id=ticket["ticket_id"],
            booking_id=booking.get("booking_id") or "",
            guest_id=guest_id,
            decision=decision,
            booking_snapshot=booking,
            policy_snapshot=order_snapshot or {},
        )
        if not case_result.get("ok"):
            return {"ok": False, "error": "refund_case_creation_failed",
                    "ticket": ticket}
        case = case_result["case"]
        existing = self.task_service.list_tasks(ticket_id=ticket["ticket_id"])
        if existing:
            return {"ok": True, "ticket": ticket, "refund_case": case,
                    "tasks": existing, "ticket_created": ticket_result.get("created", False),
                    "task_created": False, "decision": decision}
        manual_review = decision["decision"] == "MANUAL_REVIEW"
        paid = booking.get("paid_amount_cents")
        already_refunded = booking.get("already_refunded_amount_cents")
        currency = booking.get("currency") or decision.get("currency") or "CNY"

        def money(cents):
            return "待核验" if cents is None else f"{int(cents) / 100:.2f} {currency}"

        policy_windows = order_snapshot.get("windows") or []

        def describe_policy_window(item):
            parts = [item.get("label") or "未命名规则"]
            lower = item.get("min_hours_before_checkin_exclusive")
            upper = item.get("max_hours_before_checkin_inclusive")
            if lower is not None and upper is not None:
                parts.append(f"入住前 {lower} 至 {upper} 小时")
            elif lower is not None:
                parts.append(f"入住前超过 {lower} 小时")
            elif upper is not None:
                parts.append(f"入住前不超过 {upper} 小时")
            fee_type = item.get("fee_type")
            if fee_type == "none":
                parts.append("不收违约金")
            elif fee_type == "percentage":
                parts.append(f"违约金比例 {float(item.get('fee_rate') or 0) * 100:g}%")
            elif fee_type == "non_refundable":
                parts.append("不可退款")
            return "- " + "；".join(parts)

        policy_lines = [describe_policy_window(item) for item in policy_windows]
        decision_lines = [
            f"订单编号：{booking.get('booking_id') or '缺失'}",
            f"订单状态：{booking.get('booking_status') or '缺失'}",
            f"入住时间：{booking.get('check_in') or '缺失'}",
            f"系统初判：{decision.get('decision')}",
            f"判断原因：{decision.get('reason') or '未提供'}",
            f"住客异议/人工复核原因：{decision.get('manual_review_reason') or '无'}",
            f"订单实付：{money(paid)}",
            f"历史已退：{money(already_refunded)}",
            f"预计违约金：{money(decision.get('penalty_amount_cents'))}",
            f"预计可退：{money(decision.get('refundable_amount_cents'))}",
            f"政策依据：{decision.get('policy_id') or '缺失'} / {decision.get('policy_version') or '缺失'}",
            f"政策来源：{decision.get('policy_source') or '未知'}",
            "订单取消规则：",
            *(policy_lines or ["- 未取得订单创建时政策规则"]),
        ]
        task = self.task_service.create_task(
            ticket_id=ticket["ticket_id"],
            task_type="REFUND_POLICY_REVIEW" if manual_review else "REFUND_VERIFICATION",
            department="FRONT_DESK" if manual_review else "FINANCE",
            title="核验退款政策与订单凭证" if manual_review else "核验退款资格与金额",
            description=(
                "\\n".join(decision_lines)
                + "\\n\\n员工操作要求："
                + (
                    (
                        "住客已明确要求人工复核。请先阅读原始诉求、系统试算结果及住客异议；"
                        "核对订单创建时适用政策、订单状态、支付凭证和历史退款记录；"
                        "记录核验来源与结论，不得直接采用当前政策推断历史规则。"
                    )
                    if manual_review else
                    "请核对订单创建时政策快照、支付凭证及历史退款记录，并确认系统试算结果。"
                )
                + "填写结构化证据后才能完成任务；若信息缺失或冲突，转人工复核，不得自行推断。"
            ),
            priority="HIGH",
            idempotency_key=f"refund:{ticket['ticket_id']}:initial",
            actor_id="refund-workflow",
            actor_role="SYSTEM",
        )
        if not task.get("ok"):
            return {"ok": False, "error": "refund_task_creation_failed",
                    "ticket": ticket, "refund_case": case,
                    "details": task.get("error")}
        return {
            "ok": True, "ticket": ticket, "refund_case": case,
            "tasks": [task["task"]], "ticket_created": ticket_result.get("created", False),
            "task_created": task.get("created", False), "decision": decision,
        }
