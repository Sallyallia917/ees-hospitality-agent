"""Deterministic cancellation/refund eligibility evaluation. No LLM policy inference."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo


def _parse_datetime(value):
    if not value:
        raise ValueError("datetime_required")
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timezone_required")
    return parsed


def evaluate_refund(booking, policy, requested_at, order_policy_snapshot=None):
    """Return a deterministic eligibility decision.

    The order-time policy snapshot is mandatory. A request-time policy lookup
    must never be silently promoted to an order-time snapshot.
    """
    booking = booking or {}
    if not order_policy_snapshot:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "ORDER_POLICY_SNAPSHOT_MISSING",
            "reason": "缺少订单创建时适用的取消政策快照，需人工核验；不得用当前政策反推历史规则。",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "MISSING_ORDER_TIME_SNAPSHOT",
        }

    required = ("check_in", "booking_status", "paid_amount_cents", "currency")
    missing = [key for key in required if booking.get(key) is None]
    if missing:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "BOOKING_PAYMENT_DATA_INCOMPLETE",
            "reason": "订单或支付数据不完整：" + ", ".join(missing),
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }

    if str(booking["booking_status"]).lower() not in {"confirmed", "pending"}:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "BOOKING_STATUS_NOT_CANCELLABLE",
            "reason": "当前订单状态不支持自动判断取消退款资格，需人工核验。",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }

    try:
        check_in = _parse_datetime(booking["check_in"])
        requested = _parse_datetime(requested_at)
        timezone_name = order_policy_snapshot.get("timezone")
        if not timezone_name:
            raise ValueError("order_time_policy_timezone_required")
        if not order_policy_snapshot.get("policy_id") or order_policy_snapshot.get("version") is None:
            raise ValueError("order_time_policy_identity_required")
        if policy and order_policy_snapshot.get("policy_id") != policy.get("policy_id"):
            raise ValueError("current_policy_does_not_match_order_snapshot")
        zone = ZoneInfo(timezone_name)
        check_in = check_in.astimezone(zone)
        requested = requested.astimezone(zone)
        paid = int(booking["paid_amount_cents"])
        if paid < 0:
            raise ValueError("paid_amount_must_be_nonnegative")
        windows = order_policy_snapshot.get("windows") or []
        if not windows:
            raise ValueError("policy_windows_required")
        hours = Decimal(str((check_in - requested).total_seconds())) / Decimal("3600")
    except Exception as exc:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "POLICY_OR_INPUT_INVALID",
            "reason": f"退款规则或输入数据无法可靠计算：{exc}",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }

    matched = []
    for window in windows:
        lower = window.get("min_hours_before_checkin_exclusive")
        upper = window.get("max_hours_before_checkin_inclusive")
        if (lower is None or hours > Decimal(str(lower))) and (
            upper is None or hours <= Decimal(str(upper))
        ):
            matched.append(window)
    if len(matched) != 1:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "POLICY_WINDOW_NOT_UNIQUE",
            "reason": "取消政策时间窗口缺失或重叠，需人工核验。",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }

    window = matched[0]
    fee_type = window.get("fee_type")
    if fee_type == "none":
        penalty = 0
        decision = "FULL_REFUND"
    elif fee_type == "percentage":
        try:
            rate = Decimal(str(window["fee_rate"]))
            if rate < 0 or rate > 1:
                raise ValueError("fee_rate_out_of_range")
            penalty = int((Decimal(paid) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        except Exception:
            return {
                "decision": "MANUAL_REVIEW",
                "reason_code": "INVALID_PENALTY_RATE",
                "reason": "违约金比例无效，需人工核验。",
                "refundable_amount_cents": None,
                "penalty_amount_cents": None,
                "policy_source": "ORDER_TIME_SNAPSHOT",
            }
        decision = "PARTIAL_REFUND"
    elif fee_type == "non_refundable":
        penalty = paid
        decision = "NON_REFUNDABLE"
    else:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "UNKNOWN_FEE_TYPE",
            "reason": "政策费用类型无法识别，需人工核验。",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }

    already_refunded = int(booking.get("already_refunded_amount_cents") or 0)
    if already_refunded < 0 or already_refunded > paid:
        return {
            "decision": "MANUAL_REVIEW",
            "reason_code": "INVALID_REFUND_HISTORY",
            "reason": "历史退款金额异常，需人工核验。",
            "refundable_amount_cents": None,
            "penalty_amount_cents": None,
            "policy_source": "ORDER_TIME_SNAPSHOT",
        }
    refundable = max(0, paid - penalty - already_refunded)
    if decision == "NON_REFUNDABLE":
        refundable = 0
    return {
        "decision": decision,
        "reason_code": "POLICY_MATCHED",
        "reason": window.get("label") or "已匹配订单创建时的取消政策。",
        "refundable_amount_cents": refundable,
        "penalty_amount_cents": penalty,
        "currency": booking["currency"],
        "policy_id": order_policy_snapshot.get("policy_id"),
        "policy_version": order_policy_snapshot.get("version"),
        "policy_source": "ORDER_TIME_SNAPSHOT",
        "hours_before_checkin": str(hours),
    }
