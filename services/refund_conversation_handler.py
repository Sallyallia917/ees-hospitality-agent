"""Owner-scoped conversational entry points for refund appeal and negotiation.

This adapter only records authenticated guest intent. Staff review, quote creation,
task dispatch and payment execution remain separate authorized workflows.
"""
from __future__ import annotations

import hashlib
import re


APPEAL_MARKERS = ("申诉", "重新复核", "补充证据", "新证据", "复核申请")
NEGOTIATION_MARKERS = ("继续协商", "继续谈", "协商", "还价", "不接受人工方案", "不同意人工方案")


class RefundConversationHandler:
    def __init__(self, refund_case_service, quote_service,
                 appeal_service, negotiation_service, task_coordinator=None):
        self.refund_case_service = refund_case_service
        self.quote_service = quote_service
        self.appeal_service = appeal_service
        self.negotiation_service = negotiation_service
        self.task_coordinator = task_coordinator

    @staticmethod
    def _result(status, answer, action, needs_human=True, clarification=False, data=None):
        return {
            "status": status, "answer": answer, "action": action,
            "needs_human": needs_human, "clarification": clarification,
            "data": data or {},
        }

    def handle(self, message, principal, context):
        case_id = str((context or {}).get("active_refund_case_id") or "").strip()
        if not case_id:
            return None
        text = str(message or "").strip()
        if not text:
            return None
        is_appeal = any(marker in text for marker in APPEAL_MARKERS)
        is_negotiation = any(marker in text for marker in NEGOTIATION_MARKERS)
        if not (is_appeal or is_negotiation):
            return None

        from services.identity import principal_is_valid
        if not principal_is_valid(principal):
            return self._result(
                "unauthenticated", "请先完成身份验证，再继续处理退款申诉或协商。",
                "refund_followup_login_required", needs_human=False,
            )
        case = self.refund_case_service.get_case(case_id)
        if case is None or case.get("guest_id") != str(principal.customer_id):
            return self._result(
                "not_found", "没有找到可由当前账户处理的退款申请记录。",
                "refund_followup_not_found", needs_human=False,
            )

        if is_appeal:
            if case.get("refund_status") != "REJECTED":
                return self._result(
                    "appeal_not_available",
                    "当前退款申请尚未进入已拒绝状态，因此暂不能提交申诉。您可以先查看工单处理进度，或联系工作人员核实。",
                    "refund_appeal_blocked",
                    data={"refund_case_id": case_id, "refund_status": case.get("refund_status")},
                )
            fingerprint = hashlib.sha256(
                re.sub(r"\s+", "", text).encode("utf-8")
            ).hexdigest()
            result = self.appeal_service.create_appeal(
                refund_case_id=case_id,
                appellant_id=principal.customer_id,
                reason=text,
                evidence=[{
                    "type": "guest_statement",
                    "source": "authenticated_conversation",
                    "content": text,
                    "verification_status": "UNVERIFIED",
                }],
                facts={"guest_statement": text},
                idempotency_key=f"conversation-appeal:{case_id}:{fingerprint}",
            )
            if not result.get("ok"):
                return self._result(
                    "appeal_not_created",
                    "这次申诉没有创建成功。若此前提交过相同内容，请补充此前未提供的新事实、材料或明确的复核理由；系统不会把重复内容当作新证据。",
                    "refund_appeal_not_created",
                    data={"refund_case_id": case_id, "error": result.get("error")},
                )
            appeal = result["appeal"]
            task_result = (
                self.task_coordinator.ensure_appeal_review_task(appeal["appeal_id"])
                if self.task_coordinator else None
            )
            if task_result is not None and not task_result.get("ok"):
                return self._result(
                    "appeal_submitted_task_pending",
                    "申诉内容已保存，但人工审核待办暂未生成。请勿重复提交相同申诉；系统需要补建待办后工作人员才能处理。",
                    "refund_appeal_task_pending",
                    data={
                        "refund_case_id": case_id, "appeal": appeal,
                        "task_error": task_result.get("error"),
                    },
                )
            return self._result(
                "appeal_submitted",
                f"已记录您的第 {appeal['appeal_no']} 次申诉，编号 {appeal['appeal_id']}。本次内容作为您提交的陈述保存，尚未被认定为已核实证据；工作人员需要进一步审核。当前没有批准退款或执行退款。",
                "refund_appeal_submitted",
                data={
                    "refund_case_id": case_id, "appeal": appeal,
                    "created": result.get("created"),
                    "task": task_result.get("task") if task_result else None,
                },
            )

        quotes = self.quote_service.list_by_case(case_id)
        latest = quotes[-1] if quotes else None
        if latest is None or latest.get("quote_status") != "DECLINED":
            return self._result(
                "negotiation_not_available",
                "目前没有找到这笔申请中已由您拒绝的有效人工报价，因此暂不能建立协商记录。请先让工作人员将正式方案及您的决定记录到报价单中。",
                "refund_negotiation_blocked",
                data={"refund_case_id": case_id, "latest_quote_status": latest.get("quote_status") if latest else None},
            )
        fingerprint = hashlib.sha256(
            re.sub(r"\s+", "", text).encode("utf-8")
        ).hexdigest()
        key = f"conversation-negotiation:{case_id}:{latest['quote_id']}:{fingerprint}"
        created = self.negotiation_service.create_negotiation(
            refund_case_id=case_id,
            declined_quote_id=latest["quote_id"],
            actor_id=principal.customer_id,
            reason=text,
            idempotency_key=key,
        )
        if not created.get("ok"):
            if created.get("error") == "active_negotiation_exists":
                active = next((
                    item for item in self.negotiation_service.list_by_case(case_id)
                    if item.get("negotiation_status") == "OPEN"
                ), None)
                if active:
                    response = self.negotiation_service.record_response(
                        active["negotiation_id"], "COUNTER_PROPOSED",
                        principal.customer_id, text, key + ":response",
                    )
                    if response.get("ok"):
                        task_result = (
                            self.task_coordinator.ensure_negotiation_response_task(
                                active["negotiation_id"], response["event"]["event_id"]
                            ) if self.task_coordinator else None
                        )
                        if task_result is not None and not task_result.get("ok"):
                            return self._result(
                                "negotiation_recorded_task_pending",
                                "协商意见已保存，但人工待办暂未生成。系统需要补建待办后工作人员才能继续处理。",
                                "refund_negotiation_task_pending",
                                data={"refund_case_id": case_id, "negotiation": active,
                                      "response": response, "task_error": task_result.get("error")},
                            )
                        return self._result(
                            "negotiation_updated",
                            "已将您的补充意见追加到当前协商记录。协商仍在进行，工作人员需要据此继续处理。",
                            "refund_negotiation_updated",
                            data={"refund_case_id": case_id, "negotiation": active,
                                  "response": response,
                                  "task": task_result.get("task") if task_result else None},
                        )
            return self._result(
                "negotiation_not_created",
                "暂时无法建立新的协商记录。请联系工作人员核对当前报价和协商状态。",
                "refund_negotiation_not_created",
                data={"refund_case_id": case_id, "error": created.get("error")},
            )
        negotiation = created["negotiation"]
        response = self.negotiation_service.record_response(
            negotiation["negotiation_id"], "COUNTER_PROPOSED",
            principal.customer_id, text, key + ":response",
        )
        if not response.get("ok"):
            return self._result(
                "negotiation_partially_recorded",
                "已建立协商记录，但您的具体意见尚未完整写入。请联系工作人员核对，避免重复提交。",
                "refund_negotiation_partial",
                data={"refund_case_id": case_id, "negotiation": negotiation, "error": response.get("error")},
            )
        task_result = (
            self.task_coordinator.ensure_negotiation_response_task(
                negotiation["negotiation_id"], response["event"]["event_id"]
            ) if self.task_coordinator else None
        )
        if task_result is not None and not task_result.get("ok"):
            return self._result(
                "negotiation_recorded_task_pending",
                "协商记录和您的意见已保存，但人工待办暂未生成。系统需要补建待办后工作人员才能继续处理。",
                "refund_negotiation_task_pending",
                data={"refund_case_id": case_id, "negotiation": negotiation,
                      "response": response, "task_error": task_result.get("error")},
            )
        return self._result(
            "negotiation_started",
            "已记录您拒绝当前人工方案并希望继续协商的意见。协商记录已建立，工作人员需要提出新的正式报价；涉及金额或条款变化时必须生成新报价并由您重新确认。当前没有批准或执行退款。",
            "refund_negotiation_started",
            data={"refund_case_id": case_id, "negotiation": negotiation,
                  "response": response,
                  "task": task_result.get("task") if task_result else None},
        )
