# EES 2.0.3 Refund Operating Model

## 1. Data ownership

- **Booking snapshot** is the source of truth for the booking-time cancellation policy and payment facts. The evaluator must not replace a missing booking-time snapshot with the current policy.
- **RefundCase** is the source of truth for refund eligibility, calculated amounts, staff verification, manual approval and the final external refund record.
- **Task** is the unit of staff execution. Its status and append-only task events record who accepted, processed and completed each step.
- **Ticket** is the guest-facing service request container. For task-backed work, its status is a projection of linked Tasks; staff should not independently edit it while those Tasks exist.

All monetary values are integer minor units (for CNY, fen). The UI formats them as currency for display.

## 2. Initial state

On a confirmed refund request:

| Object | Initial status | Meaning |
|---|---|---|
| Ticket | `SUBMITTED` | Guest request is registered and waiting for staff |
| Task | `OPEN` | Staff task is created but not yet accepted |
| RefundCase | `PENDING_VERIFICATION` or `POLICY_REVIEW_REQUIRED` | Eligibility calculation exists, or booking-time policy evidence needs manual review |

The initial Task is one of:
- `REFUND_VERIFICATION`: finance verifies payment, prior refunds and the calculated refundable amount.
- `REFUND_POLICY_REVIEW`: front desk verifies the policy that applied when the booking was created. A current policy must not be substituted.

The staff task must show the booking ID, paid amount, prior refunded amount, calculated penalty/refund, decision reason, policy ID/version/time zone and each applicable cancellation-rule window. Unknown values must be shown as pending verification, not as zero.

## 3. Task status transitions

| Task status | Staff-facing label | Meaning |
|---|---|---|
| `OPEN` | 待接单 | Created; no staff acceptance yet |
| `ACCEPTED` | 已接单 | A staff member has accepted responsibility |
| `IN_PROGRESS` | 处理中 | Work is underway |
| `BLOCKED` | 处理受阻 | Work cannot proceed without coordination |
| `PENDING_REVIEW` | 待复核 | Work is submitted for review |
| `COMPLETED` | 已完成 | This task's execution evidence is complete |
| `CANCELLED` | 已取消 | Task was cancelled under an allowed transition |

The UI only offers transitions allowed from the current state. A Task cannot be completed with a summary alone: refund tasks require structured evidence.

## 4. Ticket status projection

For Tickets with linked Tasks, Task state is the operational source of truth:

| Linked Task aggregate | Ticket projection |
|---|---|
| All Tasks `OPEN` | `SUBMITTED` |
| Any Task `ACCEPTED`, none later | `ASSIGNED` |
| Any Task `IN_PROGRESS` or `PENDING_REVIEW` | `PROCESSING` |
| Any Task `BLOCKED` or `CANCELLED` | `ESCALATED` |
| All Tasks `COMPLETED` | `PROCESSING`, pending staff's final business confirmation |

Task completion does **not** mean the guest's issue is resolved, and it does not mean a refund has been paid. Task-backed Tickets therefore do not expose a separate free-form status editor. Tickets without Tasks may be advanced manually, but only through valid transitions.

## 5. Refund-specific lifecycle

1. **Eligibility evaluation**: `RefundPolicyEvaluator` calculates `FULL_REFUND`, `PARTIAL_REFUND`, `NON_REFUNDABLE` or `MANUAL_REVIEW` from the order-time snapshot.
2. **Policy review, when required**: completing `REFUND_POLICY_REVIEW` stores the source and conclusion in RefundCase and creates a follow-up finance `REFUND_VERIFICATION` Task.
3. **Financial verification**: staff evidence must match the order's paid and previously-refunded amounts. For automatically calculated cases, the verified refundable amount must match the policy calculation. For manual-review cases, staff must provide a reason for the manual amount.
4. **Pending final confirmation**: completing `REFUND_VERIFICATION` moves RefundCase to `VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION`. Ticket remains `PROCESSING`.
5. **Manual approval**: an authorized demo staff action moves the case to `APPROVED_FOR_MANUAL_REFUND`. This records approval only; it does not call a payment API.
6. **External refund record**: after the operator completes the refund outside EES, they enter the actual amount and payment-channel reference. RefundCase moves to `REFUND_RECORDED`; only then may the Ticket be marked `RESOLVED`.

RefundCase statuses:

| Status | Guest-facing meaning |
|---|---|
| `POLICY_REVIEW_REQUIRED` | Waiting for booking-time policy evidence |
| `PENDING_VERIFICATION` | Waiting for financial eligibility/amount verification |
| `VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION` | Verification complete; waiting for final human confirmation |
| `APPROVED_FOR_MANUAL_REFUND` | Approved; refund must be performed outside EES |
| `REFUND_RECORDED` | External refund completion and reference recorded |
| `MANUAL_REVIEW` | Needs manual investigation |
| `REJECTED` | Request not approved |

## 6. Guest follow-up behavior

A repeat question about refund progress must read the latest RefundCase projection, not infer the result from Ticket status alone. The response should include:
- understandable refund status;
- system eligibility decision and reason;
- paid amount, prior refunded amount, estimated/verified penalty and refundable amount;
- staff verification conclusion when available;
- actual refund amount and external reference only after `REFUND_RECORDED`.

Before `REFUND_RECORDED`, the guest response must explicitly say that verification or approval does not mean the money has arrived.

Guest progress is owner-scoped. Raw Ticket metadata, staff assignments, internal payment markers and unrestricted event payloads are not exposed.

## 7. Scope boundary

This is a synthetic-data workflow. EES does not connect to a real PMS/OTA or payment gateway, does not cancel a real booking and does not move money. `REFUND_RECORDED` is an operator-entered record of an external action, not an API execution result.
