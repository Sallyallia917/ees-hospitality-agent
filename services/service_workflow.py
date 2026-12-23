"""Application-level orchestration for guest service requests and staff tasks.

This workflow coordinates existing domain services. It does not perform real
hotel dispatch, maintenance, cleaning, or invoice issuance.
"""
from __future__ import annotations


TASK_PLANS = {
    "ROOM_MAINTENANCE": {
        "task_type": "REPAIR",
        "department": "ENGINEERING",
        "title": "客房设施维修",
    },
    "ROOM_CLEANING": {
        "task_type": "CLEANING",
        "department": "HOUSEKEEPING",
        "title": "客房清洁服务",
    },
    "INVOICE": {
        "task_type": "BILLING_REVIEW",
        "department": "FINANCE",
        "title": "发票申请审核",
    },
}

GUEST_TASK_STATUS_LABELS = {
    "OPEN": "等待工作人员接单",
    "ACCEPTED": "已接单，等待处理",
    "IN_PROGRESS": "工作人员处理中",
    "BLOCKED": "处理遇到问题，正在协调",
    "PENDING_REVIEW": "处理完成，等待复核",
    "COMPLETED": "已完成",
    "CANCELLED": "任务已取消",
}


class ServiceWorkflow:
    """Coordinate Ticket lifecycle with linked staff Task execution."""

    def __init__(self, ticket_service, task_service, refund_case_service=None):
        self.ticket_service = ticket_service
        self.task_service = task_service
        self.refund_case_service = refund_case_service

    @staticmethod
    def _ticket_status_for_tasks(tasks):
        """Derive a guest-facing Ticket status from all linked operational Tasks."""
        if not tasks:
            return None

        statuses = {str(task.get("status") or "").upper() for task in tasks}
        if statuses == {"COMPLETED"}:
            # Task completion is evidence of execution, not guest acceptance.
            # Keep the Ticket in PROCESSING until a staff member confirms resolution.
            return "PROCESSING"
        if "BLOCKED" in statuses or "CANCELLED" in statuses:
            return "ESCALATED"
        if statuses.intersection({"IN_PROGRESS", "PENDING_REVIEW"}):
            return "PROCESSING"
        if "ACCEPTED" in statuses:
            return "ASSIGNED"
        if "OPEN" in statuses:
            return "SUBMITTED"
        return None

    def sync_ticket_status(self, ticket_id, actor_id="service-workflow"):
        """Synchronize the parent Ticket after Task changes; safe to retry."""
        ticket_result = self.ticket_service.get_ticket(ticket_id, staff=True)
        if not ticket_result.get("ok"):
            return {"ok": False, "error": "ticket_not_found"}
        canonical = self.ticket_service.get_canonical_ticket_by_id(ticket_id)
        if canonical is None:
            return {"ok": False, "error": "ticket_not_found"}
        if canonical["ticket_id"] != ticket_id:
            return {
                "ok": True, "changed": False, "ticket": canonical,
                "reason": "duplicate_ticket_is_read_only",
            }
        ticket_id = canonical["ticket_id"]

        tasks = self.task_service.list_tasks(ticket_id=ticket_id)
        target_status = self._ticket_status_for_tasks(tasks)
        ticket = ticket_result["ticket"]
        current_status = ticket["status"]

        if target_status is None or target_status == current_status:
            return {
                "ok": True, "changed": False, "ticket": ticket,
                "reason": "no_status_change_required",
            }

        # Never reopen or downgrade a Ticket that staff has already advanced
        # manually. A blocked task can still move ESCALATED back to PROCESSING.
        lower_targets = {
            "ASSIGNED": {"SUBMITTED"},
            "PROCESSING": {"SUBMITTED", "ASSIGNED"},
            "PENDING_USER": {"SUBMITTED"},
        }
        if target_status in lower_targets.get(current_status, set()):
            return {
                "ok": True, "changed": False, "ticket": ticket,
                "reason": "ticket_already_ahead_of_task_projection",
            }

        if current_status in {"RESOLVED", "CANCELLED", "CLOSED"}:
            return {
                "ok": True, "changed": False, "ticket": ticket,
                "reason": "ticket_is_terminal",
            }

        # Ticket transitions are intentionally not a free-form projection.
        # Complete work may need to pass through PROCESSING before RESOLVED.
        transition_path = []
        if target_status == "RESOLVED" and current_status in {
            "SUBMITTED", "ASSIGNED", "PENDING_USER"
        }:
            transition_path.append("PROCESSING")
        if current_status == "PENDING_USER" and target_status == "ASSIGNED":
            target_status = "PROCESSING"
            transition_path = ["PROCESSING"]
        transition_path.append(target_status)

        latest_ticket = ticket
        changed = False
        for next_status in transition_path:
            if latest_ticket["status"] == next_status:
                continue
            updated = self.ticket_service.update_ticket(
                ticket_id,
                next_status,
                actor=str(actor_id or "service-workflow"),
                note="由关联员工任务状态自动同步",
            )
            if not updated.get("ok"):
                return {
                    "ok": False,
                    "error": "ticket_status_sync_failed",
                    "details": updated.get("error"),
                    "ticket": latest_ticket,
                    "target_status": target_status,
                }
            latest_ticket = updated["ticket"]
            changed = True

        return {
            "ok": True, "changed": changed, "ticket": latest_ticket,
            "target_status": target_status,
        }

    def transition_task(
        self, task_id, new_status, actor_id, actor_role,
        note="", assignee_id=None, result_summary=None, result_evidence=None,
    ):
        """Transition a Task, then project its aggregate state onto the Ticket.

        Task persistence is authoritative. If Ticket synchronization fails after
        the Task commit, the result reports that partial outcome explicitly and
        sync_ticket_status() can be retried without replaying the Task transition.
        """
        task = self.task_service.get_task(task_id)
        if task is None:
            return {"ok": False, "error": "not_found"}

        if new_status == "COMPLETED" and task.get("task_type") == "REFUND_VERIFICATION":
            refund_case = None
            if self.refund_case_service is not None:
                refund_case = (
                    next(
                        (item for item in self.refund_case_service.list_by_ticket(task["ticket_id"])
                         if item["refund_case_id"] == task["refund_case_id"]),
                        None,
                    )
                    if task.get("refund_case_id")
                    else self.refund_case_service.get_by_ticket(task["ticket_id"])
                )
            if refund_case is None:
                return {"ok": False, "error": "refund_case_not_found"}
            evidence = result_evidence if isinstance(result_evidence, dict) else {}
            booking_snapshot = refund_case.get("booking_snapshot") or {}
            for evidence_key, snapshot_key in (
                ("paid_amount_cents", "paid_amount_cents"),
                ("already_refunded_amount_cents", "already_refunded_amount_cents"),
                ("currency", "currency"),
            ):
                if evidence.get(evidence_key) != booking_snapshot.get(snapshot_key):
                    return {
                        "ok": False,
                        "error": "refund_evidence_does_not_match_order_snapshot",
                        "field": evidence_key,
                    }
            decision = refund_case.get("decision") or {}
            expected_refund = decision.get("refundable_amount_cents")
            if expected_refund is not None and evidence.get("refundable_amount_cents") != expected_refund:
                return {
                    "ok": False,
                    "error": "refund_amount_differs_from_policy_calculation",
                    "expected_refundable_amount_cents": expected_refund,
                }
            if decision.get("decision") == "MANUAL_REVIEW" and not str(evidence.get("manual_override_reason") or "").strip():
                return {"ok": False, "error": "manual_review_reason_required"}

        result = self.task_service.transition_task(
            task_id,
            new_status,
            actor_id=actor_id,
            actor_role=actor_role,
            note=note,
            assignee_id=assignee_id,
            result_summary=result_summary,
            result_evidence=result_evidence,
        )
        if not result.get("ok"):
            return result

        refund_case_sync = None
        updated_task = result.get("task") or {}
        if (
            new_status == "COMPLETED"
            and updated_task.get("task_type") in {"REFUND_POLICY_REVIEW", "REFUND_VERIFICATION"}
            and self.refund_case_service is not None
        ):
            refund_case = (
                next(
                    (item for item in self.refund_case_service.list_by_ticket(task["ticket_id"])
                     if item["refund_case_id"] == updated_task.get("refund_case_id")),
                    None,
                )
                if updated_task.get("refund_case_id")
                else self.refund_case_service.get_by_ticket(task["ticket_id"])
            )
            if refund_case:
                target_case_status = (
                    "PENDING_VERIFICATION"
                    if updated_task.get("task_type") == "REFUND_POLICY_REVIEW"
                    else "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION"
                )
                task_events = self.task_service.list_events(task_id)
                completed_event = next(
                    (event for event in reversed(task_events)
                     if event.get("to_status") == "COMPLETED"),
                    {},
                )
                event_payload = completed_event.get("payload") or {}
                evidence = event_payload.get("result_evidence") or {}
                evidence = evidence if isinstance(evidence, dict) else {}
                verified_amount = evidence.get("refundable_amount_cents")
                paid_amount = evidence.get("paid_amount_cents")
                refunded_amount = evidence.get("already_refunded_amount_cents")
                derived_penalty = (
                    int(paid_amount) - int(refunded_amount) - int(verified_amount)
                    if all(value is not None for value in (paid_amount, refunded_amount, verified_amount))
                    else None
                )
                evidence_record = {
                    **evidence,
                    "penalty_amount_cents": derived_penalty,
                    "result_summary": result.get("task", {}).get("result_summary"),
                    "verified_by": actor_id,
                    "verified_at": result.get("task", {}).get("updated_at"),
                }
                evidence_key = (
                    "policy_review"
                    if updated_task.get("task_type") == "REFUND_POLICY_REVIEW"
                    else "staff_verification"
                )
                decision_patch = {evidence_key: evidence_record}
                refund_case_sync = self.refund_case_service.update_status(
                    refund_case["refund_case_id"], target_case_status,
                    actor_id=actor_id,
                    note="退款核验任务已完成；尚未执行真实退款。",
                    decision_patch=decision_patch,
                )
                if not refund_case_sync.get("ok"):
                    result["refund_case_sync"] = refund_case_sync
                elif updated_task.get("task_type") == "REFUND_POLICY_REVIEW":
                    policy_evidence = evidence if isinstance(evidence, dict) else {}
                    followup = self.task_service.create_task(
                        ticket_id=task["ticket_id"],
                        task_type="REFUND_VERIFICATION",
                        department="FINANCE",
                        title="依据已核实政策核验退款金额",
                        description=(
                            "前置政策核验已完成。"
                            f"政策编号：{policy_evidence.get('policy_id') or '待核对'}；"
                            f"版本：{policy_evidence.get('policy_version') or '待核对'}；"
                            f"来源凭证：{policy_evidence.get('source_reference') or '未提供'}。"
                            f"政策核验结论：{policy_evidence.get('conclusion') or '未提供'}。"
                            "请依据订单支付凭证、历史退款记录和上述政策来源核验退款金额；"
                            "若仍无法确认，填写人工复核原因，不得猜测金额。"
                        ),
                        priority="HIGH",
                        idempotency_key=f"refund:{refund_case['refund_case_id']}:verification-after-policy-review",
                        refund_case_id=refund_case["refund_case_id"],
                        actor_id=actor_id,
                        actor_role=actor_role,
                    )
                    result["followup_task"] = followup
                    if not followup.get("ok"):
                        result["followup_task_sync_error"] = followup.get("error")

        ticket_sync = self.sync_ticket_status(
            task["ticket_id"], actor_id=actor_id
        )
        result["ticket_sync"] = ticket_sync
        if refund_case_sync is not None:
            result["refund_case_sync"] = refund_case_sync
        return result

    def get_guest_ticket_progress(self, ticket_id, guest_id):
        """Return only owner-authorized, guest-safe progress for a Ticket."""
        ticket_result = self.ticket_service.get_ticket(
            ticket_id, guest_id=guest_id
        )
        if not ticket_result.get("ok"):
            return {"ok": False, "error": "not_found"}

        ticket = self.ticket_service.get_canonical_ticket_by_id(
            ticket_id, guest_id=guest_id
        )
        if ticket is None:
            return {"ok": False, "error": "not_found"}
        ticket_id = ticket["ticket_id"]
        tasks = self.task_service.list_tasks(ticket_id=ticket_id)
        safe_tasks = [
            {
                "task_id": task["task_id"],
                "title": task["title"],
                "status": task["status"],
                "status_label": GUEST_TASK_STATUS_LABELS.get(
                    task["status"], "处理中"
                ),
                "result_summary": (
                    task.get("result_summary")
                    if task.get("status") == "COMPLETED" else None
                ),
                "updated_at": task.get("updated_at"),
            }
            for task in tasks
        ]

        statuses = {task["status"] for task in safe_tasks}
        if not safe_tasks:
            progress_label = {
                "SUBMITTED": "已提交，等待工作人员受理",
                "ASSIGNED": "工作人员已受理",
                "PROCESSING": "工作人员处理中",
                "PENDING_USER": "等待您补充信息",
                "ESCALATED": "已转交工作人员协调处理",
                "RESOLVED": "工单已解决",
                "CANCELLED": "申请已取消",
                "CLOSED": "工单已关闭",
            }.get(ticket["status"], "等待工作人员处理")
        elif statuses == {"COMPLETED"}:
            progress_label = (
                "服务任务已完成，等待工作人员确认结果"
                if ticket["status"] not in {"RESOLVED", "CLOSED"}
                else "所有服务事项均已完成"
            )
        elif "OPEN" in statuses and "COMPLETED" in statuses:
            progress_label = "前一阶段已完成，后续核验任务等待工作人员接单"
        elif "BLOCKED" in statuses:
            progress_label = "服务处理中遇到问题，工作人员正在协调"
        elif "CANCELLED" in statuses:
            progress_label = "部分服务任务已取消，请联系工作人员确认后续安排"
        elif "PENDING_REVIEW" in statuses:
            progress_label = "服务事项已处理，正在等待复核"
        elif "IN_PROGRESS" in statuses:
            progress_label = "工作人员正在处理您的服务请求"
        elif "ACCEPTED" in statuses:
            progress_label = "工作人员已接单，等待开始处理"
        else:
            progress_label = "服务请求已提交，等待工作人员接单"

        refund_summary = None
        if self.refund_case_service is not None:
            refund_case = self.refund_case_service.get_by_ticket(ticket_id)
            if refund_case:
                decision = refund_case.get("decision") or {}
                verification = decision.get("staff_verification") or {}
                policy_review = decision.get("policy_review") or {}
                refund_summary = {
                    "refund_status": refund_case.get("refund_status"),
                    "decision": decision.get("decision"),
                    "reason": decision.get("reason"),
                    "reason_code": decision.get("reason_code"),
                    "paid_amount_cents": (refund_case.get("booking_snapshot") or {}).get("paid_amount_cents"),
                    "already_refunded_amount_cents": (refund_case.get("booking_snapshot") or {}).get("already_refunded_amount_cents"),
                    "refundable_amount_cents": verification.get("refundable_amount_cents", decision.get("refundable_amount_cents")),
                    "penalty_amount_cents": verification.get("penalty_amount_cents", decision.get("penalty_amount_cents")),
                    "currency": verification.get("currency", decision.get("currency") or "CNY"),
                    "policy_id": decision.get("policy_id"),
                    "policy_version": decision.get("policy_version"),
                    "verification_conclusion": verification.get("conclusion"),
                    "verification_summary": verification.get("result_summary"),
                    "policy_review_conclusion": policy_review.get("conclusion") or policy_review.get("result_summary"),
                    "policy_review_source_reference": policy_review.get("source_reference"),
                    "refund_record_amount_cents": (decision.get("refund_record") or {}).get("amount_cents"),
                    "refund_record_reference": (decision.get("refund_record") or {}).get("reference"),
                }

        # Do not expose raw Ticket metadata/history or staff assignment data
        # through the guest progress contract.
        safe_ticket = {
            "ticket_id": ticket["ticket_id"],
            "status": ticket["status"],
            "updated_at": ticket["updated_at"],
        }
        return {
            "ok": True,
            "ticket": safe_ticket,
            "progress_label": progress_label,
            "tasks": safe_tasks,
            "refund_summary": refund_summary,
        }

    def submit_service_request(self, ticket_payload, actor_id="ees-service-workflow",
                               actor_role="SYSTEM"):
        ticket_result = self.ticket_service.create_ticket(**ticket_payload)
        if not ticket_result.get("ok"):
            return {
                "ok": False,
                "error": "ticket_creation_failed",
                "details": ticket_result.get("error"),
            }

        ticket = ticket_result["ticket"]
        issue_type = ticket.get("issue_type") or (ticket.get("metadata") or {}).get("issue_type")
        plan = TASK_PLANS.get(issue_type)
        if plan is None:
            return {
                "ok": True,
                "ticket": ticket,
                "tasks": [],
                "task_required": False,
                "ticket_created": bool(ticket_result.get("created")),
                "task_created": False,
            }

        existing_tasks = self.task_service.list_tasks(ticket_id=ticket["ticket_id"])
        if ticket["status"] in {"RESOLVED", "CLOSED", "CANCELLED"}:
            # A replay/progress enquiry against a terminal Ticket must never
            # reopen it or create a fresh operational Task.
            return {
                "ok": True,
                "ticket": ticket,
                "tasks": existing_tasks,
                "task_required": bool(existing_tasks),
                "ticket_created": bool(ticket_result.get("created")),
                "task_created": False,
                "reused_terminal_ticket": True,
            }

        # Ticket ID scopes the task key. Replaying the same confirmed request
        # or retrying after a partial failure cannot create a duplicate Task.
        task_result = self.task_service.create_task(
            ticket_id=ticket["ticket_id"],
            task_type=plan["task_type"],
            department=plan["department"],
            title=plan["title"],
            description=ticket.get("description") or "",
            priority=ticket.get("priority") or "NORMAL",
            idempotency_key=(
                f"service-workflow:{ticket['ticket_id']}:{plan['task_type']}:v1"
            ),
            actor_id=actor_id,
            actor_role=actor_role,
        )
        if not task_result.get("ok"):
            return {
                "ok": False,
                "error": "task_creation_failed",
                "details": task_result.get("error"),
                "ticket": ticket,
                "tasks": [],
                "ticket_created": bool(ticket_result.get("created")),
            }

        return {
            "ok": True,
            "ticket": ticket,
            "tasks": [task_result["task"]],
            "task_required": True,
            "ticket_created": bool(ticket_result.get("created")),
            "task_created": bool(task_result.get("created")),
        }
