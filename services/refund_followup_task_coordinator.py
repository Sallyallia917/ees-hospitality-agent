"""Create idempotent staff follow-up Tasks from persisted refund events.

This coordinator does not approve refunds, create quotes, or execute payments.
"""
from __future__ import annotations


class RefundFollowupTaskCoordinator:
    def __init__(self, task_service, refund_case_service,
                 appeal_service, negotiation_service):
        self.task_service = task_service
        self.refund_case_service = refund_case_service
        self.appeal_service = appeal_service
        self.negotiation_service = negotiation_service

    def ensure_appeal_review_task(self, appeal_id):
        appeal = self.appeal_service.get_appeal(appeal_id)
        if appeal is None:
            return {"ok": False, "error": "appeal_not_found"}
        case = self.refund_case_service.get_case(appeal["refund_case_id"])
        if case is None:
            return {"ok": False, "error": "refund_case_not_found"}
        return self.task_service.create_task(
            ticket_id=case["ticket_id"],
            task_type="REFUND_APPEAL_REVIEW",
            department="MANAGEMENT",
            title=f"退款申诉审核 · 第{appeal['appeal_no']}次",
            description=(
                f"审核申诉 {appeal_id}。请核验用户新增证据和事实，"
                "记录证据评估、审核决定及下一步动作。"
            ),
            priority="HIGH",
            idempotency_key=f"refund-appeal-review:{appeal_id}",
            actor_id="refund-followup-coordinator",
            actor_role="SYSTEM",
            refund_case_id=case["refund_case_id"],
        )

    def ensure_negotiation_response_task(self, negotiation_id, response_event_id):
        negotiation = self.negotiation_service.get(negotiation_id)
        if negotiation is None:
            return {"ok": False, "error": "negotiation_not_found"}
        events = self.negotiation_service.list_events(negotiation_id)
        event = next((
            item for item in events
            if item["event_id"] == str(response_event_id)
        ), None)
        if event is None or event["event_type"] != "USER_COUNTER_PROPOSED":
            return {"ok": False, "error": "guest_counterproposal_event_not_found"}
        case = self.refund_case_service.get_case(negotiation["refund_case_id"])
        if case is None:
            return {"ok": False, "error": "refund_case_not_found"}
        message = (event.get("payload") or {}).get("message", "")
        return self.task_service.create_task(
            ticket_id=case["ticket_id"],
            task_type="REFUND_NEGOTIATION_RESPONSE",
            department="FRONT_DESK",
            title=f"退款协商响应 · 第{negotiation['negotiation_no']}轮",
            description=(
                f"处理协商 {negotiation_id} 中住客的新意见。"
                f"住客意见：{message}"
            ),
            priority="HIGH",
            idempotency_key=f"refund-negotiation-response:{response_event_id}",
            actor_id="refund-followup-coordinator",
            actor_role="SYSTEM",
            refund_case_id=case["refund_case_id"],
        )
