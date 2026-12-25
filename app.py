from datetime import date, datetime, timedelta, timezone
import hmac
import json
import os
import uuid
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

from services.auth_service import authenticate_demo_user
from services.booking_service import BookingService
from services.identity import principal_is_valid
from services.retrieval import load_knowledge
from services.rag_service import answer_question, generate_with_optional_llm
from services.intent_router import route_question
from services.context_manager import default_context, clear_dialogue_state
from services.conversation_orchestrator import ConversationOrchestrator
from services.ticket_service import TicketService, STATUSES, TRANSITIONS
from services.task_service import TaskService, TASK_TRANSITIONS
from services.service_workflow import ServiceWorkflow
from services.refund_case_service import RefundCaseService
from services.refund_workflow import RefundWorkflow
from services.quote_service import QuoteService
from services.refund_appeal_service import RefundAppealService
from services.refund_negotiation_service import RefundNegotiationService
from services.refund_conversation_handler import RefundConversationHandler
from services.refund_followup_task_coordinator import RefundFollowupTaskCoordinator

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
st.set_page_config(page_title="EES 酒旅服务助手", page_icon="🏡", layout="wide")

st.title("EES 酒旅服务助手")
st.caption(
    "MVP 1.9 · 多轮上下文 + 订单只读查询 + MECE 统一工单演示。"
    "所有订单、账号和政策均为合成演示数据，不连接真实酒店系统。"
)

if "ees_context" not in st.session_state:
    st.session_state.ees_context = default_context()
if "ees_history" not in st.session_state:
    st.session_state.ees_history = []
if "ees_booking_service" not in st.session_state:
    st.session_state.ees_booking_service = BookingService()
if "ees_conversation_orchestrator" not in st.session_state:
    st.session_state.ees_conversation_orchestrator = ConversationOrchestrator(
        st.session_state.ees_booking_service
    )

ticket_db_path = os.getenv(
    "EES_TICKET_DB_PATH",
    str(ROOT / "data" / "tickets.sqlite3")
)

if "ees_ticket_service" not in st.session_state:
    st.session_state.ees_ticket_service = TicketService(ticket_db_path)

if "ees_task_service" not in st.session_state:
    st.session_state.ees_task_service = TaskService(ticket_db_path)

if "ees_refund_case_service" not in st.session_state:
    st.session_state.ees_refund_case_service = RefundCaseService(ticket_db_path)

if "ees_quote_service" not in st.session_state:
    st.session_state.ees_quote_service = QuoteService(ticket_db_path)

if "ees_refund_appeal_service" not in st.session_state:
    st.session_state.ees_refund_appeal_service = RefundAppealService(ticket_db_path)

if "ees_refund_negotiation_service" not in st.session_state:
    st.session_state.ees_refund_negotiation_service = RefundNegotiationService(ticket_db_path)

if "ees_refund_followup_task_coordinator" not in st.session_state:
    st.session_state.ees_refund_followup_task_coordinator = RefundFollowupTaskCoordinator(
        st.session_state.ees_task_service,
        st.session_state.ees_refund_case_service,
        st.session_state.ees_refund_appeal_service,
        st.session_state.ees_refund_negotiation_service,
    )

if "ees_refund_followup_handler" not in st.session_state:
    st.session_state.ees_refund_followup_handler = RefundConversationHandler(
        st.session_state.ees_refund_case_service,
        st.session_state.ees_quote_service,
        st.session_state.ees_refund_appeal_service,
        st.session_state.ees_refund_negotiation_service,
        st.session_state.ees_refund_followup_task_coordinator,
    )

st.session_state.ees_conversation_orchestrator.refund_followup_handler = (
    st.session_state.ees_refund_followup_handler
)

if "ees_refund_workflow" not in st.session_state:
    st.session_state.ees_refund_workflow = RefundWorkflow(
        st.session_state.ees_ticket_service,
        st.session_state.ees_task_service,
        st.session_state.ees_refund_case_service,
    )

st.session_state.ees_conversation_orchestrator.refund_workflow = (
    st.session_state.ees_refund_workflow
)

st.session_state.ees_conversation_orchestrator.ticket_service = (
    st.session_state.ees_ticket_service
)

if "ees_service_workflow" not in st.session_state:
    st.session_state.ees_service_workflow = ServiceWorkflow(
        st.session_state.ees_ticket_service,
        st.session_state.ees_task_service,
        st.session_state.ees_refund_case_service,
    )

st.session_state.ees_conversation_orchestrator.service_workflow = (
    st.session_state.ees_service_workflow
)

def clear_authentication():
    st.session_state.pop("ees_principal", None)
    st.session_state.pop("ees_booking_results", None)
    st.session_state.pop("ees_selected_booking", None)
    st.session_state.pop("ees_qa_result", None)
    st.session_state.pop("qa_question", None)
    clear_dialogue_state(st.session_state.ees_context)
    st.session_state.ees_history = []

principal = st.session_state.get("ees_principal")
if principal is not None and not principal_is_valid(principal):
    clear_authentication()
    st.warning("演示登录已过期，请重新登录。")
    principal = None

with st.sidebar:
    st.subheader("演示账户")
    if principal is None:
        with st.form("demo_login_form"):
            account_id = st.text_input("演示账号")
            demo_pin = st.text_input("演示 PIN", type="password")
            login_submitted = st.form_submit_button("登录", type="primary")
        if login_submitted:
            auth = authenticate_demo_user(account_id.strip(), demo_pin)
            if auth["ok"]:
                st.session_state.ees_principal = auth["principal"]
                st.session_state.pop("ees_booking_results", None)
                clear_dialogue_state(st.session_state.ees_context)
                st.session_state.ees_history = []
                st.session_state.pop("ees_qa_result", None)
                st.session_state.pop("qa_question", None)
                st.success("演示身份验证成功。")
                st.rerun()
            else:
                st.error("账号或 PIN 不正确。")
    else:
        st.success("已通过演示身份认证")
        st.caption(f"认证方式：{principal.auth_method}")
        st.caption(f"有效期至：{principal.expires_at}")
        if st.button("退出登录"):
            clear_authentication()
            st.rerun()
    st.divider()
    st.caption("演示环境说明")
    st.info("订单查询为只读；取消政策仅展示，不执行取消或退款。")

tab_qa, tab_booking, tab_tickets = st.tabs(["门店知识问答", "我的订单", "工单跟踪"])

with tab_qa:
    kb = load_knowledge(ROOT / "knowledge" / "property_faq.json")
    property_id = st.selectbox("知识库门店", ["DEMO-HOMESTAY-001"], key="qa_property")
    st.caption(f"知识条目：{len(kb)}")
    q = st.text_input("请输入住客问题", placeholder="例如：入住时间是什么？", key="qa_question")
    if st.button("提交问题", type="primary", disabled=not q.strip(), key="qa_submit"):
        conversational = st.session_state.ees_conversation_orchestrator.handle_booking_query(
            q, principal=st.session_state.get("ees_principal"),
            history=st.session_state.ees_history, context=st.session_state.ees_context
        )
        if conversational["handled"]:
            route = conversational["route"]
            result = {
                "answer": conversational["answer"], "knowledge_ids": [], "sources": [],
                "grounded": False, "needs_human": conversational["needs_human"],
                "reason": route["reason"], "action": conversational["action"],
                "booking_status": conversational["status"],
                "booking_data": conversational["data"],
                "needs_clarification": conversational["needs_clarification"],
                "audit_id": conversational["audit_id"],
            }
        else:
            route = conversational["route"]
            if route["action"] == "rag_answer":
                result = generate_with_optional_llm(q, answer_question(q, property_id, kb))
            else:
                result = {
                    "answer": route["response"], "knowledge_ids": [], "sources": [],
                    "grounded": False, "needs_human": route["needs_human"],
                    "reason": route["reason"], "action": route["action"],
                }
        st.session_state.ees_qa_result = {"route": route, "result": result}
        st.session_state.ees_history.append({
            "intent": route["intent"], "sub_intent": route["sub_intent"], "question": q
        })
        st.session_state.ees_history = st.session_state.ees_history[-8:]
    if "ees_qa_result" in st.session_state:
        payload = st.session_state.ees_qa_result
        result, route = payload["result"], payload["route"]
        st.subheader("答复")
        st.write(result["answer"])
        c1, c2, c3 = st.columns(3)
        c1.metric("有知识依据", "是" if result["grounded"] else "否")
        c2.metric("需要人工", "是" if result["needs_human"] else "否")
        c3.metric("动作", result["action"])
        st.caption(result["reason"])
        with st.expander("业务判断与回复路径"):
            st.json({k: route[k] for k in (
                "intent", "sub_intent", "classification_method", "order_dependency",
                "order_status", "data_dependencies", "knowledge_required",
                "realtime_data_required", "risk_level", "action"
            )})
        if result.get("booking_data"):
            data = result["booking_data"]
            st.markdown("#### 已验证的订单信息")
            st.json(data.get("booking") or {})
            if data.get("missing_fields"):
                st.warning("部分关联数据缺失：" + "、".join(data["missing_fields"]))
            if result.get("audit_id"):
                st.caption("订单查询审计编号：" + result["audit_id"])
        with st.expander("检索来源"):
            st.json(result["sources"])

with tab_booking:
    st.subheader("我的订单")
    if principal is None:
        st.info("请先在左侧完成演示身份认证。未认证状态不能查询订单。")
    else:
        st.caption("仅返回当前演示身份所属订单。默认最多显示最近三笔；可按入住日期、房型、门店和订单状态筛选。")
        with st.form("booking_search_form"):
            c1, c2 = st.columns(2)
            date_from = c1.date_input("入住日期起", value=None)
            date_to = c2.date_input("入住日期止", value=None)
            room_type = st.text_input("房型包含", placeholder="例如：双床")
            property_filter = st.selectbox(
                "门店", ["全部", "DEMO-HOMESTAY-001", "DEMO-HOTEL-002"]
            )
            status_filter = st.selectbox(
                "订单状态", ["全部", "confirmed", "completed", "cancelled"]
            )
            search_submitted = st.form_submit_button("查询我的订单", type="primary")
        if search_submitted:
            filters = {}
            if date_from:
                filters["check_in_from"] = date_from.isoformat()
            if date_to:
                filters["check_in_to"] = date_to.isoformat()
            if room_type.strip():
                filters["room_type"] = room_type.strip()
            if property_filter != "全部":
                filters["property_id"] = property_filter
            if status_filter != "全部":
                filters["booking_status"] = status_filter
            response = st.session_state.ees_booking_service.search_my_bookings(
                principal, filters=filters, limit=3
            )
            st.session_state.ees_booking_results = response
            st.session_state.pop("ees_selected_booking", None)

        response = st.session_state.get("ees_booking_results")
        if response:
            if response["status"] == "ok":
                rows = response["matched_bookings"]
                st.caption(f"查询成功 · 返回 {len(rows)} 笔（最多三笔）")
                labels = {
                    f'{row["booking_id"]}｜{row["room_type"]}｜{row["check_in"][:10]}': row["booking_id"]
                    for row in rows
                }
                selected_label = st.selectbox("选择订单查看详情", list(labels.keys()))
                selected_id = labels[selected_label]
                if st.button("查看订单详情", key="booking_detail_button"):
                    st.session_state.ees_selected_booking = selected_id
                if st.session_state.get("ees_selected_booking"):
                    detail = st.session_state.ees_booking_service.get_my_booking(
                        principal, st.session_state.ees_selected_booking
                    )
                    if detail["status"] in ("ok", "data_incomplete"):
                        booking = detail["booking"]
                        prop = detail["property"]
                        policy = detail["cancellation_policy"]
                        st.markdown("#### 订单信息")
                        status = booking.get("booking_status", "unknown")
                        status_labels = {
                            "confirmed": "已确认",
                            "completed": "已完成",
                            "cancelled": "已取消",
                        }
                        c_status, c_room, c_dates = st.columns(3)
                        c_status.metric("订单状态", status_labels.get(status, status))
                        c_room.metric("房型", booking.get("room_type") or "未提供")
                        c_dates.metric("入住日期", str(booking.get("check_in") or "")[:10] or "未提供")
                        st.caption("订单状态来自演示订单数据；当前版本仅查询和展示，不修改订单状态。")
                        st.json(booking)
                        refund_detail = st.session_state.ees_booking_service.get_my_refund_booking(
                            principal, st.session_state.ees_selected_booking
                        )
                        if refund_detail.get("status") == "ok":
                            payment = refund_detail.get("booking") or {}
                            paid = payment.get("paid_amount_cents")
                            refunded = payment.get("already_refunded_amount_cents")
                            currency = payment.get("currency") or "CNY"
                            def booking_money(cents):
                                return "未记录" if cents is None else f"{int(cents) / 100:.2f} {currency}"
                            remaining = (
                                max(0, int(paid) - int(refunded or 0))
                                if paid is not None else None
                            )
                            st.markdown("#### 订单支付信息")
                            c_paid, c_refunded, c_balance = st.columns(3)
                            c_paid.metric("订单实付", booking_money(paid))
                            c_refunded.metric("历史已退", booking_money(refunded))
                            c_balance.metric("未退款余额（未扣违约金）", booking_money(remaining))
                            st.caption("支付信息仅对当前已认证订单本人展示；未退款余额不等于最终可退金额。")
                        else:
                            st.warning("暂时无法读取订单支付信息；退款资格与金额需由工作人员核验。")
                        st.markdown("#### 房源信息")
                        if prop:
                            st.write(f'**{prop["property_name"]}** · {prop["property_type"]}')
                            location = prop.get("location") or {}
                            st.write(f'{location.get("city", "")} · {location.get("address_display", "")}')
                            st.write("设施：" + "、".join(prop.get("facilities") or []))
                            st.write("入住说明：" + str(prop.get("check_in_instructions") or "暂无"))
                        else:
                            st.warning("房源信息不完整。")
                        st.markdown("#### 订单绑定的取消政策")
                        if policy:
                            st.caption(
                                f'政策编号：{policy["policy_id"]} · 版本：{policy["version"]} · 时区：{policy["timezone"]}'
                            )
                            for window in policy.get("windows", []):
                                parts = [window.get("label", "规则说明缺失")]
                                lower = window.get("min_hours_before_checkin_exclusive")
                                upper = window.get("max_hours_before_checkin_inclusive")
                                if lower is not None and upper is not None:
                                    parts.append(f"入住前 {lower} 至 {upper} 小时")
                                elif lower is not None:
                                    parts.append(f"入住前超过 {lower} 小时")
                                elif upper is not None:
                                    parts.append(f"入住前不超过 {upper} 小时")
                                if window.get("fee_type") == "percentage":
                                    parts.append(f"违约金 {float(window.get('fee_rate') or 0) * 100:g}%")
                                elif window.get("fee_type") == "none":
                                    parts.append("不收违约金")
                                elif window.get("fee_type") == "non_refundable":
                                    parts.append("不可退款")
                                st.write("• " + "；".join(parts))
                            st.warning("以上为订单绑定政策；最终可退金额还需按申请时点、历史退款及订单快照计算，不会执行取消或退款。")
                        else:
                            st.warning("未找到该订单绑定的政策，不能推断取消规则。")
                        if detail.get("missing_fields"):
                            st.warning("数据缺失：" + "、".join(detail["missing_fields"]))
                        st.caption(f'审计事件编号：{detail["audit_id"]}')
                    else:
                        st.error("订单详情暂不可用，请稍后重试或联系人工。")
                st.caption(f'查询审计事件编号：{response["audit_id"]}')
            elif response["status"] == "not_found":
                st.info("没有找到符合条件的本人订单。")
            elif response["status"] == "unauthenticated":
                clear_authentication()
                st.error("登录状态已失效，请重新登录。")
            else:
                st.error("订单查询暂不可用，系统未返回订单数据。")


with tab_tickets:
    st.subheader("对话自动创建的工单")
    st.caption("工单由 AI 对话中的确认动作自动创建；本页面仅用于查看和跟踪，不提供住客手动创建入口。")
    if principal is None:
        st.info("请先完成演示身份认证。")
    else:
        mine = st.session_state.ees_ticket_service.list_tickets(guest_id=principal.customer_id)
        if mine:
            status_labels = {
                "SUBMITTED": "已提交，等待工作人员接单",
                "ASSIGNED": "已指派处理人员",
                "PROCESSING": "处理中",
                "PENDING_USER": "等待您补充信息",
                "RESOLVED": "已解决",
                "CLOSED": "已关闭",
                "ESCALATED": "已转交工作人员协调",
                "CANCELLED": "已取消申请",
            }
            category_labels = {
                "TRANSACTION_ORDER": "交易与订单",
                "STAY_SERVICE": "住宿服务",
                "COMPLAINT_EXPERIENCE": "投诉与体验",
                "BILLING_DOCUMENT": "票据与财务",
                "CONSULTATION_OTHER": "咨询与其他",
            }
            for ticket in mine:
                with st.expander(f'{ticket["ticket_id"]} · {category_labels.get(ticket["category"], ticket["category"])} · {status_labels.get(ticket["status"], ticket["status"])}'):
                    st.write(ticket["description"])
                    st.caption(f'关联订单：{ticket.get("booking_id") or "无"} · 优先级：{ticket["priority"]} · 创建：{ticket["created_at"]}')
                    progress = st.session_state.ees_service_workflow.get_guest_ticket_progress(
                        ticket["ticket_id"], principal.customer_id
                    )
                    if progress.get("ok"):
                        st.info(progress["progress_label"])
                        refund_summary = progress.get("refund_summary")
                        if refund_summary:
                            st.markdown("**退款核验信息**")
                            refund_labels = {
                                "POLICY_REVIEW_REQUIRED": "待核验订单创建时政策",
                                "PENDING_VERIFICATION": "待核验退款资格与金额",
                                "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION": "核验完成，待人工最终确认",
                                "APPROVED_FOR_MANUAL_REFUND": "已批准，待人工登记退款",
                                "REFUND_RECORDED": "已登记退款",
                                "MANUAL_REVIEW": "转人工复核",
                                "REJECTED": "退款申请未通过",
                            }
                            st.info("退款状态：" + refund_labels.get(refund_summary.get("refund_status"), refund_summary.get("refund_status") or "待处理"))
                            decision = refund_summary.get("decision") or "待核验"
                            st.write("系统初判：" + decision + "；" + str(refund_summary.get("reason") or "暂无判断说明"))
                            currency = refund_summary.get("currency") or "CNY"
                            def display_money(cents):
                                return "待核验" if cents is None else f'{int(cents) / 100:.2f} {currency}'
                            c_paid, c_penalty, c_refund = st.columns(3)
                            c_paid.metric("订单实付", display_money(refund_summary.get("paid_amount_cents")))
                            c_penalty.metric("预计违约金", display_money(refund_summary.get("penalty_amount_cents")))
                            c_refund.metric("预计可退", display_money(refund_summary.get("refundable_amount_cents")))
                            if refund_summary.get("policy_review_conclusion"):
                                st.info(
                                    "订单政策复核：" + str(refund_summary.get("policy_review_conclusion"))
                                    + "；来源凭证：" + str(refund_summary.get("policy_review_source_reference") or "未提供")
                                )
                            if refund_summary.get("verification_conclusion") or refund_summary.get("verification_summary"):
                                st.success("员工核验结果：" + str(refund_summary.get("verification_conclusion") or refund_summary.get("verification_summary")))
                            if refund_summary.get("refund_status") == "REFUND_RECORDED":
                                st.success(
                                    "退款已登记：" + display_money(refund_summary.get("refund_record_amount_cents"))
                                    + "；凭证编号：" + str(refund_summary.get("refund_record_reference") or "未提供")
                                )
                            if refund_summary.get("refund_status") != "REFUND_RECORDED":
                                st.caption("注意：核验完成不等于退款已到账；需人工最终确认并登记。")
                        for task in progress["tasks"]:
                            st.markdown(f'**{task["title"]}** · {task["status_label"]}')
                            if task.get("result_summary"):
                                st.success("处理结果：" + task["result_summary"])
                            st.caption("最近更新：" + str(task.get("updated_at") or "暂无记录"))
                    st.markdown("**工单处理记录**")
                    st.json(ticket["history"])
        else:
            st.caption("当前没有由对话自动创建的工单。请在对话中提出订单问题或退款申请。")

    st.divider()
    st.markdown("#### 员工处理工作台（演示）")
    configured_staff_pin = os.getenv("EES_DEMO_STAFF_PIN", "")
    if not configured_staff_pin:
        st.info("员工工作台默认关闭。请在本地 .env 配置 EES_DEMO_STAFF_PIN 后启用；不要在公开演示环境使用真实客户数据。")
    else:
        with st.form("demo_staff_login_form"):
            staff_pin_input = st.text_input("演示员工 PIN", type="password")
            staff_login = st.form_submit_button("进入员工工作台")
        if staff_login:
            st.session_state.ees_demo_staff_authenticated = hmac.compare_digest(
                staff_pin_input, configured_staff_pin
            )
        if st.session_state.get("ees_demo_staff_authenticated"):
            if st.button("退出员工工作台", key="staff_logout"):
                st.session_state.ees_demo_staff_authenticated = False
                st.rerun()
            pending_sync_ticket_id = st.session_state.get("ees_pending_ticket_sync")
            if pending_sync_ticket_id:
                st.warning("员工任务已保存，但关联工单状态尚未同步。请重试同步，不要重复提交任务。")
                if st.button("重试工单状态同步", key="retry_ticket_status_sync"):
                    sync_result = st.session_state.ees_service_workflow.sync_ticket_status(
                        pending_sync_ticket_id, actor_id="demo-staff"
                    )
                    if sync_result.get("ok"):
                        st.session_state.pop("ees_pending_ticket_sync", None)
                        st.success("工单状态同步完成。")
                        st.rerun()
                    else:
                        st.error(
                            "同步仍未完成："
                            + str(sync_result.get("error") or sync_result.get("details"))
                        )

            all_tasks = st.session_state.ees_task_service.list_tasks(limit=200)
            st.markdown("##### 员工执行任务")
            if not all_tasks:
                st.caption("暂无由服务工作流生成的员工任务。")
            else:
                task_status_labels_for_select = {
                    "OPEN": "待接单", "ACCEPTED": "已接单", "IN_PROGRESS": "处理中",
                    "BLOCKED": "处理受阻", "PENDING_REVIEW": "待复核",
                    "COMPLETED": "已完成", "CANCELLED": "已取消",
                }
                task_labels = {
                    f'{task["task_id"]} · {task["title"]} · {task["department"]} · {task_status_labels_for_select.get(task["status"], task["status"])}': task["task_id"]
                    for task in all_tasks
                }
                selected_task_label = st.selectbox(
                    "选择执行任务", list(task_labels.keys()), key="staff_task_select"
                )
                selected_task_id = task_labels[selected_task_label]
                selected_task = st.session_state.ees_task_service.get_task(selected_task_id)
                parent_result = st.session_state.ees_ticket_service.get_ticket(
                    selected_task["ticket_id"], staff=True
                )
                st.write("**" + selected_task["title"] + "**")
                st.caption(
                    f'任务编号：{selected_task["task_id"]} · '
                    f'关联工单：{selected_task["ticket_id"]} · '
                    f'部门：{selected_task["department"]} · '
                    f'优先级：{selected_task["priority"]}'
                )
                st.markdown("**任务说明与处理依据**")
                st.write(selected_task.get("description") or "暂无任务说明")
                if parent_result.get("ok"):
                    ticket_status_labels_for_task = {
                        "SUBMITTED": "已提交，等待接单", "ASSIGNED": "已指派",
                        "PROCESSING": "处理中", "PENDING_USER": "等待住客补充",
                        "ESCALATED": "升级协调", "RESOLVED": "已解决",
                        "CANCELLED": "已取消", "CLOSED": "已关闭",
                    }
                    parent_ticket = parent_result["ticket"]
                    st.caption(
                        "关联工单状态：" +
                        ticket_status_labels_for_task.get(parent_ticket["status"], parent_ticket["status"])
                    )
                    st.caption("住客请求：" + parent_ticket["description"])
                task_status_labels = {
                    "OPEN": "待接单", "ACCEPTED": "已接单", "IN_PROGRESS": "处理中",
                    "BLOCKED": "处理受阻", "PENDING_REVIEW": "待复核",
                    "COMPLETED": "已完成", "CANCELLED": "已取消",
                }
                st.caption("任务当前状态：" + task_status_labels.get(selected_task["status"], selected_task["status"]))
                refund_case = (
                    st.session_state.ees_refund_case_service.get_case(selected_task["refund_case_id"])
                    if selected_task.get("refund_case_id")
                    else st.session_state.ees_refund_case_service.get_by_ticket(selected_task["ticket_id"])
                )
                if refund_case:
                    decision = refund_case.get("decision") or {}
                    policy_snapshot = refund_case.get("policy_snapshot") or {}
                    verification = decision.get("staff_verification") or {}
                    case_status = refund_case.get("refund_status")
                    refund_case_status_labels = {
                        "POLICY_REVIEW_REQUIRED": "待核验订单创建时政策",
                        "PENDING_VERIFICATION": "待核验退款资格与金额",
                        "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION": "核验完成，待人工最终确认",
                        "APPROVED_FOR_MANUAL_REFUND": "已审批，待外部退款完成后登记",
                        "REFUND_RECORDED": "外部退款已登记",
                        "MANUAL_REVIEW": "转人工复核",
                        "REJECTED": "退款申请未通过",
                    }
                    st.info("退款业务状态：" + refund_case_status_labels.get(case_status, case_status or "待处理"))
                    st.markdown("##### 退款订单与政策依据")
                    currency = verification.get("currency") or decision.get("currency") or "CNY"
                    def staff_money(cents):
                        return "待核验" if cents is None else f"{int(cents) / 100:.2f} {currency}"
                    c_paid, c_refunded, c_penalty, c_refundable = st.columns(4)
                    c_paid.metric("订单实付", staff_money((refund_case.get("booking_snapshot") or {}).get("paid_amount_cents")))
                    c_refunded.metric("历史已退", staff_money((refund_case.get("booking_snapshot") or {}).get("already_refunded_amount_cents")))
                    c_penalty.metric(
                        "核验违约金" if verification else "系统预计违约金",
                        staff_money(verification.get("penalty_amount_cents", decision.get("penalty_amount_cents"))),
                    )
                    c_refundable.metric(
                        "核验可退金额" if verification else "系统预计可退",
                        staff_money(verification.get("refundable_amount_cents", decision.get("refundable_amount_cents"))),
                    )
                    st.write("系统初判：" + str(decision.get("decision") or "待核验"))
                    st.write("判断依据：" + str(decision.get("reason") or "暂无"))
                    policy_review = decision.get("policy_review") or {}
                    if policy_review:
                        st.info(
                            "订单创建时政策复核："
                            + str(policy_review.get("conclusion") or policy_review.get("result_summary") or "已核实")
                            + "；来源凭证：" + str(policy_review.get("source_reference") or "未提供")
                        )
                    st.caption("政策版本：" + str(policy_snapshot.get("policy_id") or policy_review.get("policy_id") or "缺失") + " / " + str(policy_snapshot.get("version") or policy_review.get("policy_version") or "缺失") + "；时区：" + str(policy_snapshot.get("timezone") or "缺失"))
                    for window in policy_snapshot.get("windows") or []:
                        st.write("• " + str(window.get("label") or "规则说明缺失"))
                    if verification:
                        st.success("最近员工核验结论：" + str(verification.get("conclusion") or verification.get("result_summary") or "已提交结构化证据"))
                    st.caption("上述金额为订单快照及核验记录；本演示系统不连接支付渠道，不执行真实退款。")
                    case_status = refund_case.get("refund_status")
                    if case_status == "VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION":
                        verified_refundable = verification.get(
                            "refundable_amount_cents", decision.get("refundable_amount_cents")
                        )
                        if verified_refundable is not None and int(verified_refundable) <= 0:
                            reject_note = st.text_input("不予退款处理备注", key=f"refund_reject_note_{selected_task_id}")
                            if st.button("确认不予退款并结束申请", key=f"refund_reject_{selected_task_id}"):
                                rejected = st.session_state.ees_refund_case_service.update_status(
                                    refund_case["refund_case_id"],
                                    "REJECTED",
                                    actor_id="demo-staff",
                                    note=reject_note or "经政策及支付核验，当前可退款金额为零。",
                                )
                                if rejected.get("ok"):
                                    ticket_update = st.session_state.ees_ticket_service.update_ticket(
                                        selected_task["ticket_id"], "RESOLVED",
                                        actor="demo-staff",
                                        note="退款申请经核验不符合退款条件，已向住客反馈。",
                                    )
                                    if ticket_update.get("ok"):
                                        st.success("已记录不予退款结论，工单已解决。")
                                    else:
                                        st.warning("不予退款结论已记录，但工单状态更新失败：" + str(ticket_update.get("error")))
                                    st.rerun()
                                else:
                                    st.error("不予退款登记失败：" + str(rejected.get("error")))
                        else:
                            approval_note = st.text_input("人工审批备注", key=f"refund_approval_note_{selected_task_id}")
                            if st.button("人工确认退款方案（不执行资金操作）", key=f"refund_approve_{selected_task_id}"):
                                approval = st.session_state.ees_refund_case_service.update_status(
                                    refund_case["refund_case_id"],
                                    "APPROVED_FOR_MANUAL_REFUND",
                                    actor_id="demo-staff",
                                    note=approval_note or "员工已完成人工审批；需在支付渠道另行执行并登记。",
                                )
                                if approval.get("ok"):
                                    st.success("已记录人工审批。请在实际支付渠道完成退款后，再登记退款凭证。")
                                    st.rerun()
                                else:
                                    st.error("人工审批失败：" + str(approval.get("error")))
                    elif case_status == "APPROVED_FOR_MANUAL_REFUND":
                        approved_amount = verification.get("refundable_amount_cents", decision.get("refundable_amount_cents"))
                        refund_amount_input = st.number_input(
                            "实际退款金额（分）", min_value=0,
                            value=int(approved_amount or 0), step=1,
                            key=f"refund_record_amount_{selected_task_id}",
                        )
                        refund_reference = st.text_input(
                            "支付渠道退款凭证编号（演示）",
                            key=f"refund_record_reference_{selected_task_id}",
                        )
                        if st.button("登记已完成的退款", key=f"refund_record_{selected_task_id}"):
                            if not refund_reference.strip():
                                st.error("请填写支付渠道退款凭证编号。")
                            elif approved_amount is not None and int(refund_amount_input) != int(approved_amount):
                                st.error("实际退款金额与已审批金额不一致，不能登记完成。")
                            else:
                                from datetime import datetime, timezone
                                recorded = st.session_state.ees_refund_case_service.update_status(
                                    refund_case["refund_case_id"],
                                    "REFUND_RECORDED",
                                    actor_id="demo-staff",
                                    note="员工登记支付渠道已完成的退款；系统未执行资金操作。",
                                    decision_patch={"refund_record": {
                                        "amount_cents": int(refund_amount_input),
                                        "currency": currency,
                                        "reference": refund_reference.strip(),
                                        "recorded_by": "demo-staff",
                                        "recorded_at": datetime.now(timezone.utc).isoformat(),
                                    }},
                                )
                                if recorded.get("ok"):
                                    ticket_update = st.session_state.ees_ticket_service.update_ticket(
                                        selected_task["ticket_id"], "RESOLVED",
                                        actor="demo-staff",
                                        note="退款已由员工在外部支付渠道完成并登记凭证。",
                                    )
                                    if ticket_update.get("ok"):
                                        st.success("退款凭证已登记，关联工单已标记为已解决。")
                                    else:
                                        st.warning("退款凭证已登记，但工单未能自动标记为已解决：" + str(ticket_update.get("error")))
                                    st.rerun()
                                else:
                                    st.error("退款登记失败：" + str(recorded.get("error")))
                    elif case_status == "REFUND_RECORDED":
                        refund_record = decision.get("refund_record") or {}
                        st.success("已登记退款：" + staff_money(refund_record.get("amount_cents")) + "；凭证：" + str(refund_record.get("reference") or "未提供"))
                        linked_ticket = st.session_state.ees_ticket_service.get_ticket(selected_task["ticket_id"], staff=True).get("ticket") or {}
                        if linked_ticket.get("status") != "RESOLVED":
                            if st.button("同步工单为已解决", key=f"refund_ticket_resolve_{selected_task_id}"):
                                resolved = st.session_state.ees_ticket_service.update_ticket(
                                    selected_task["ticket_id"], "RESOLVED",
                                    actor="demo-staff",
                                    note="退款已登记完成。",
                                )
                                if resolved.get("ok"):
                                    st.success("工单已解决。")
                                    st.rerun()
                                else:
                                    st.error("工单状态同步失败：" + str(resolved.get("error")))
                if selected_task.get("assignee_id"):
                    st.caption("当前接手人：" + selected_task["assignee_id"])
                if selected_task.get("result_summary"):
                    st.info("执行结果：" + selected_task["result_summary"])

                allowed_next = sorted(TASK_TRANSITIONS.get(selected_task["status"], set()))
                if allowed_next:
                    task_status_options = {
                        "ACCEPTED": "接单", "IN_PROGRESS": "开始处理",
                        "BLOCKED": "处理受阻", "PENDING_REVIEW": "提交复核",
                        "COMPLETED": "完成任务", "CANCELLED": "取消任务",
                    }
                    next_task_status = st.selectbox(
                        "任务下一步状态",
                        allowed_next,
                        format_func=lambda value: f"{value} · {task_status_options.get(value, value)}",
                        key=f"staff_task_status_{selected_task_id}",
                    )
                    task_actor_id = st.text_input(
                        "员工标识（演示）", value="demo-staff",
                        key=f"staff_task_actor_{selected_task_id}",
                    )
                    task_assignee = st.text_input(
                        "接手员工标识", value=selected_task.get("assignee_id") or "",
                        key=f"staff_task_assignee_{selected_task_id}",
                    )
                    task_note = st.text_input(
                        "处理备注", key=f"staff_task_note_{selected_task_id}"
                    )
                    task_result_summary = st.text_area(
                        "执行结果摘要（完成任务时必填）",
                        key=f"staff_task_result_{selected_task_id}",
                    )
                    refund_evidence_text = ""
                    followup_evidence_text = ""
                    if selected_task.get("task_type") == "REFUND_POLICY_REVIEW":
                        st.info("完成政策复核任务必须提供：订单创建时政策编号、版本、历史档案/订单来源凭证、核验结论。不能用当前政策代替历史快照；暂时找不到凭证时，请将任务标记为“处理受阻”，不要伪造证据完成。")
                        refund_evidence_text = st.text_area(
                            "政策核验结构化证据（JSON）",
                            value='{"policy_id":"","policy_version":"","source_reference":"","conclusion":""}',
                            key=f"refund_policy_evidence_{selected_task_id}",
                        )
                    elif selected_task.get("task_type") == "REFUND_VERIFICATION":
                        st.info("完成财务核验任务必须提供：订单实付、历史已退款、核验后可退金额、币种、支付/退款核验凭证和结论。若处于人工复核，必须填写人工调整原因；缺少凭证时不要直接完成任务。")
                        refund_booking = (refund_case or {}).get("booking_snapshot") or {}
                        refund_decision = (refund_case or {}).get("decision") or {}
                        refund_evidence_default = {
                            "paid_amount_cents": refund_booking.get("paid_amount_cents", 0),
                            "already_refunded_amount_cents": refund_booking.get("already_refunded_amount_cents", 0),
                            "refundable_amount_cents": refund_decision.get("refundable_amount_cents"),
                            "currency": refund_booking.get("currency") or "CNY",
                            "verification_reference": "",
                            "conclusion": "",
                            "manual_override_reason": "",
                        }
                        refund_evidence_text = st.text_area(
                            "退款核验结构化证据（JSON）",
                            value=json.dumps(refund_evidence_default, ensure_ascii=False, indent=2),
                            key=f"refund_verification_evidence_{selected_task_id}",
                        )
                    elif selected_task.get("task_type") == "REFUND_APPEAL_REVIEW":
                        appeal_id = (selected_task.get("idempotency_key") or "").split(":", 1)[-1]
                        appeal = st.session_state.ees_refund_appeal_service.get_appeal(appeal_id)
                        if appeal:
                            st.info(
                                f"申诉编号：{appeal_id} · 第 {appeal.get('appeal_no')} 次申诉。"
                                "用户陈述和附件均需由工作人员独立核验，不能直接视为已证实事实。"
                            )
                            st.write("申诉理由：" + str(appeal.get("appeal_reason") or ""))
                            st.write("用户提交材料：")
                            st.json(appeal.get("evidence") or [])
                        appeal_evidence_default = {
                            "appeal_id": appeal_id,
                            "reviewer_id": "demo-staff",
                            "review_decision": "REJECT",
                            "review_note": "",
                            "evidence_assessment": [{
                                "reference": "",
                                "verification_status": "UNVERIFIED",
                                "conclusion": "",
                            }],
                            "next_action": "MAINTAIN_REJECTION",
                        }
                        followup_evidence_text = st.text_area(
                            "申诉审核结构化结果（JSON）",
                            value=json.dumps(appeal_evidence_default, ensure_ascii=False, indent=2),
                            key=f"appeal_review_evidence_{selected_task_id}",
                        )
                    elif selected_task.get("task_type") == "REFUND_NEGOTIATION_RESPONSE":
                        description = selected_task.get("description") or ""
                        negotiation_id = (
                            description.split("处理协商 ", 1)[1].split(" 中", 1)[0]
                            if "处理协商 " in description else ""
                        )
                        response_event_id = (
                            selected_task.get("idempotency_key") or ""
                        ).split(":", 1)[-1]
                        st.info(
                            f"协商编号：{negotiation_id} · 住客意见事件：{response_event_id}。"
                            "如需改变退款金额或实质条款，必须创建新报价并重新取得用户确认。"
                        )
                        quote_amount = st.number_input(
                            "本轮建议退款金额（分）", min_value=0, step=1,
                            key=f"negotiation_quote_amount_{selected_task_id}",
                        )
                        quote_currency = st.text_input(
                            "报价币种", value="CNY",
                            key=f"negotiation_quote_currency_{selected_task_id}",
                        )
                        quote_summary = st.text_area(
                            "人工方案说明",
                            key=f"negotiation_quote_summary_{selected_task_id}",
                        )
                        quote_change_reason = st.text_input(
                            "新报价版本变更原因",
                            value="根据住客新增协商意见提出新方案",
                            key=f"negotiation_quote_reason_{selected_task_id}",
                        )
                        if st.button("生成新报价并记录人工方案", key=f"negotiation_create_quote_{selected_task_id}"):
                            if not negotiation_id or not response_event_id:
                                st.error("无法从任务记录解析协商编号或住客意见事件。")
                            elif not quote_summary.strip():
                                st.error("请填写人工方案说明。")
                            else:
                                case_for_quote = refund_case or {}
                                expiry = (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat()
                                quote_result = st.session_state.ees_quote_service.create_quote(
                                    case_for_quote.get("refund_case_id"),
                                    int(quote_amount), quote_currency, expiry,
                                    "demo-staff",
                                    terms={"summary": quote_summary.strip()},
                                    change_reason=quote_change_reason.strip() or None,
                                )
                                if not quote_result.get("ok"):
                                    st.error("报价创建失败：" + str(quote_result.get("error")))
                                else:
                                    quote = quote_result["quote"]
                                    offer_result = st.session_state.ees_refund_negotiation_service.record_offer(
                                        negotiation_id, quote["quote_id"], "demo-staff",
                                        quote_summary.strip(),
                                        f"staff-offer:{selected_task_id}:{quote['quote_id']}",
                                    )
                                    if offer_result.get("ok"):
                                        st.session_state[f"ees_negotiation_quote_{selected_task_id}"] = quote
                                        st.success(
                                            f"已创建第 {quote['quote_version']} 版报价 {quote['quote_id']}，"
                                            "并记录人工方案。请通过住客沟通渠道取得确认；系统未执行退款。"
                                        )
                                    else:
                                        st.error("报价已创建，但协商方案记录失败：" + str(offer_result.get("error")))
                        saved_quote = st.session_state.get(f"ees_negotiation_quote_{selected_task_id}")
                        if saved_quote:
                            st.success(
                                f"当前任务报价：{saved_quote['quote_id']} · "
                                f"版本 {saved_quote['quote_version']} · "
                                f"{saved_quote['amount_cents']} {saved_quote['currency']}"
                            )
                        negotiation_evidence_default = {
                            "negotiation_id": negotiation_id,
                            "source_response_event_id": response_event_id,
                            "offer_summary": quote_summary or "已记录人工响应",
                            "next_action": "WAIT_FOR_GUEST_CONFIRMATION",
                            "staff_actor_id": "demo-staff",
                            "offer_quote_id": saved_quote.get("quote_id") if saved_quote else None,
                            "quote_version": saved_quote.get("quote_version") if saved_quote else None,
                            "no_quote_reason": "" if saved_quote else "本轮仅解释政策或收集信息，未改变报价金额及条款",
                        }
                        followup_evidence_text = st.text_area(
                            "协商响应完成证据（JSON）",
                            value=json.dumps(negotiation_evidence_default, ensure_ascii=False, indent=2),
                            key=f"negotiation_response_evidence_{selected_task_id}",
                        )
                    if st.button("保存任务状态", key=f"staff_task_update_{selected_task_id}"):
                        evidence = None
                        if next_task_status == "COMPLETED" and refund_evidence_text.strip():
                            try:
                                evidence = json.loads(refund_evidence_text)
                            except json.JSONDecodeError:
                                st.error("退款核验证据必须是有效 JSON。")
                                st.stop()
                        if next_task_status == "COMPLETED" and followup_evidence_text.strip():
                            try:
                                evidence = json.loads(followup_evidence_text)
                            except json.JSONDecodeError:
                                st.error("退款后续任务证据必须是有效 JSON。")
                                st.stop()
                        if (
                            next_task_status == "COMPLETED"
                            and selected_task.get("task_type") == "REFUND_APPEAL_REVIEW"
                        ):
                            review = st.session_state.ees_refund_appeal_service.review_appeal(
                                evidence.get("appeal_id"),
                                evidence.get("review_decision"),
                                evidence.get("reviewer_id"),
                                evidence.get("review_note"),
                                evidence_assessment=evidence.get("evidence_assessment"),
                            )
                            if not review.get("ok"):
                                st.error("申诉审核记录失败：" + str(review.get("error")))
                                st.stop()
                        updated_task = st.session_state.ees_service_workflow.transition_task(
                            selected_task_id,
                            next_task_status,
                            actor_id=task_actor_id.strip(),
                            actor_role="DEMO_STAFF",
                            note=task_note,
                            assignee_id=(
                                task_assignee.strip()
                                if next_task_status == "ACCEPTED" and task_assignee.strip()
                                else None
                            ),
                            result_summary=(
                                task_result_summary.strip()
                                if next_task_status == "COMPLETED"
                                else None
                            ),
                            result_evidence=evidence,
                        )
                        if updated_task.get("ok"):
                            ticket_sync = updated_task.get("ticket_sync") or {}
                            refund_case_sync = updated_task.get("refund_case_sync") or {}
                            followup_task = updated_task.get("followup_task") or {}
                            if ticket_sync.get("ok", True) and refund_case_sync.get("ok", True) and followup_task.get("ok", True):
                                st.session_state.pop("ees_pending_ticket_sync", None)
                                if followup_task.get("task"):
                                    st.success("政策核验已完成，系统已自动生成下一步财务退款核验任务。")
                                else:
                                    st.success("员工任务状态已更新，关联工单与退款记录已同步。")
                                st.rerun()
                            if not refund_case_sync.get("ok", True):
                                st.error("任务已保存，但退款记录同步失败：" + str(refund_case_sync.get("error") or refund_case_sync.get("details")))
                            if followup_task and not followup_task.get("ok", True):
                                st.error("政策核验已完成，但后续财务任务创建失败：" + str(followup_task.get("error")))
                            else:
                                st.session_state.ees_pending_ticket_sync = selected_task["ticket_id"]
                                st.error(
                                    "任务状态已保存，但工单状态同步失败："
                                    + str(ticket_sync.get("error") or ticket_sync.get("details"))
                                    + "。可使用上方按钮重试同步。"
                                )
                        else:
                            task_error = updated_task.get("error", "unknown_error")
                            if task_error == "refund_evidence_incomplete":
                                missing_fields = updated_task.get("missing_fields") or []
                                field_labels = {
                                    "policy_id": "订单创建时政策编号",
                                    "policy_version": "政策版本",
                                    "source_reference": "历史政策来源凭证",
                                    "conclusion": "政策核验结论",
                                    "paid_amount_cents": "订单实付金额（分）",
                                    "already_refunded_amount_cents": "历史已退款金额（分）",
                                    "refundable_amount_cents": "核验后可退金额（分）",
                                    "currency": "币种",
                                    "verification_reference": "支付/退款核验凭证",
                                }
                                missing_text = "、".join(
                                    field_labels.get(field, field) for field in missing_fields
                                )
                                st.error("任务未完成：退款结构化证据不完整。尚缺：" + (missing_text or "必填字段"))
                                st.info("请根据任务说明和订单凭证补齐结构化 JSON；不能用空字符串或仅填写处理摘要代替核验证据。")
                            elif task_error == "refund_evidence_does_not_match_order_snapshot":
                                st.error("任务未完成：核验证据中的" + str(updated_task.get("field") or "订单字段") + "与订单快照不一致，请先核对原始凭证。")
                            elif task_error == "refund_amount_differs_from_policy_calculation":
                                expected = updated_task.get("expected_refundable_amount_cents")
                                st.error(f"任务未完成：可退金额与系统政策试算不一致。系统试算为 {expected} 分，请核对政策和订单数据。")
                            elif task_error == "manual_review_reason_required":
                                st.error("任务未完成：该订单处于人工复核状态，必须填写人工调整原因。")
                            else:
                                st.error("任务更新失败：" + task_error)
                else:
                    st.caption("该任务已处于终态，不能继续变更。")

            st.divider()
            st.markdown("##### 工单管理（原有功能）")
            all_tickets = st.session_state.ees_ticket_service.list_tickets(staff=True)
            if not all_tickets:
                st.caption("暂无待处理工单。")
            else:
                ticket_status_labels_for_select = {
                    "SUBMITTED": "已提交", "ASSIGNED": "已指派", "PROCESSING": "处理中",
                    "PENDING_USER": "等待住客补充", "ESCALATED": "升级协调",
                    "RESOLVED": "已解决", "CANCELLED": "已取消", "CLOSED": "已关闭",
                }
                ticket_labels = {
                    f'{t["ticket_id"]} · {t["category"]} · {ticket_status_labels_for_select.get(t["status"], t["status"])}': t["ticket_id"]
                    for t in all_tickets
                }
                selected_label = st.selectbox("选择工单", list(ticket_labels.keys()), key="staff_ticket_select")
                selected_id = ticket_labels[selected_label]
                selected = st.session_state.ees_ticket_service.get_ticket(selected_id, staff=True)["ticket"]
                st.write(selected["description"])
                ticket_current_labels = {
                    "SUBMITTED": "已提交，等待受理", "ASSIGNED": "已指派",
                    "PROCESSING": "处理中", "PENDING_USER": "等待住客补充",
                    "ESCALATED": "升级协调", "RESOLVED": "已解决",
                    "CANCELLED": "已取消", "CLOSED": "已关闭",
                }
                st.caption("当前状态：" + ticket_current_labels.get(selected["status"], selected["status"]))
                linked_tasks = st.session_state.ees_task_service.list_tasks(ticket_id=selected_id)
                if linked_tasks:
                    st.info("该工单关联员工任务，工单状态由任务状态聚合同步；请在上方任务区处理，不要重复手工调整工单状态。")
                else:
                    allowed_ticket_next = sorted(TRANSITIONS.get(selected["status"], set()))
                    if not allowed_ticket_next:
                        st.caption("当前工单已处于终态，没有可执行的下一状态。")
                    else:
                        ticket_status_labels = {
                            "ASSIGNED": "已指派", "PROCESSING": "处理中",
                            "PENDING_USER": "等待住客补充", "ESCALATED": "升级协调",
                            "RESOLVED": "已解决", "CANCELLED": "已取消", "CLOSED": "已关闭",
                        }
                        next_status = st.selectbox(
                            "工单下一步状态", allowed_ticket_next,
                            format_func=lambda value: f"{value} · {ticket_status_labels.get(value, value)}",
                            key="staff_ticket_status",
                        )
                        staff_note = st.text_input("处理备注", key="staff_ticket_note")
                        assignee = st.text_input("指派员工（演示标识）", key="staff_ticket_assignee")
                        if st.button("保存工单状态", key="staff_ticket_update"):
                            updated = st.session_state.ees_ticket_service.update_ticket(
                                selected_id, next_status, actor="demo-staff", note=staff_note,
                                assigned_to=assignee.strip() or None
                            )
                            if updated["ok"]:
                                st.success("状态已更新。")
                                st.rerun()
                            else:
                                st.error("状态更新失败：" + updated["error"])
        else:
            st.warning("请先通过演示员工 PIN 验证。员工 PIN 仅用于本地原型隔离，不构成生产级 RBAC。")

st.divider()
st.caption(
    "能力边界：当前订单能力使用合成数据进行身份认证与只读查询；"
    "AI 对话确认后可自动创建本地演示工单；一级类别采用交易与订单、住宿服务、投诉与体验、票据与财务、咨询与其他，"
    "具体问题通过 issue_type 标记；不连接真实 PMS/OTA，不执行退款或现场服务，不连接真实派单系统。"
)
