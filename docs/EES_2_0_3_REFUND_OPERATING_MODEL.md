# EES 2.0.3 Refund Operating Model

## 1. Product principle and lifecycle boundary

A guest asking about a refund is not yet authorizing a refund request. EES must first evaluate eligibility and calculate a quote. It must not create a Ticket, RefundCase or staff Task until the guest either accepts an eligible quote or explicitly authorizes a human review.

The lifecycle is:

`REQUEST → ORDER/POLICY LOOKUP → ELIGIBILITY EVALUATION → REFUND QUOTE → GUEST DECISION → (REFUND TASK | HUMAN REVIEW TASK | NO CASE) → STAFF VERIFICATION → HUMAN APPROVAL → EXTERNAL REFUND RECORD → GUEST UPDATE`

The four decision outcomes are distinct:
- `FULL_REFUND`: eligible for the full remaining refundable balance.
- `PARTIAL_REFUND`: eligible after the policy penalty and prior refunds are deducted.
- `NON_REFUNDABLE`: no self-service refund amount is available; do not create a normal refund task.
- `MANUAL_REVIEW`: the system cannot safely determine eligibility/amount; ask the guest whether they want human review before creating a case.

**Superseded in EES 2.0.4:** a passed check-in time does not independently determine refund eligibility. The evaluator must first validate the immutable booking-time policy snapshot and then apply its applicable time window, including any post-check-in rule. If the snapshot is missing, conflicting or unverifiable, the result is `MANUAL_REVIEW`; the system must not infer `NON_REFUNDABLE` from elapsed time.

## 2. Source of truth

- **Booking-time policy snapshot**: immutable source for the cancellation policy applicable when the booking was made. A current policy must never silently replace it.
- **Booking/payment snapshot**: source for check-in time, booking status, paid amount, currency and previously refunded amount.
- **RefundCase**: source for the evaluated decision, guest-authorized review, staff verification, approval and final external refund record.
- **Task**: unit of staff execution; status and append-only task events record responsibility, progress and evidence.
- **Ticket**: guest-facing case container created only after guest confirmation or explicit authorization for human review.
- **Conversation context**: stores the current quote, original request, guest decision and handoff reason during the active dialogue. On case creation, the original request, quote and guest statement are copied into Ticket metadata/description and RefundCase events so staff can understand why the case exists.

All money is stored as integer minor units (for CNY, fen). UI displays formatted currency. Unknown values are null/“待核验”, never silently converted to zero.

## 3. Guest decision gate

### 3.1 Full or partial refund quote

The assistant must show:
- booking ID, room/property, booking status and check-in date;
- paid amount and prior refunded amount;
- matched order-time cancellation window and policy ID/version;
- penalty rate/amount and estimated refundable amount;
- calculation reason and quote timestamp.

Then ask the guest to choose:
- **Accept quote**: create the refund Ticket, RefundCase and finance verification Task.
- **Do not accept / request human review**: create a human review Ticket/Task and preserve the quoted amount plus the guest's objection.
- **Cancel request**: create no Ticket, RefundCase or Task.

The quote must be recalculated at confirmation time. If the decision or amount changed, show the new quote and ask for confirmation again; do not create a task against a stale quote.

### 3.2 Non-refundable result

For `NON_REFUNDABLE`, explain the applicable rule politely and state that no self-service refund task has been created. Offer human review for exceptional circumstances or disputed booking facts. Only create a manual-review case after the guest explicitly asks for it.

### 3.3 Cannot calculate safely

For `MANUAL_REVIEW`, explain which source evidence is missing or inconsistent. Do not present an invented amount and do not create a normal refund task. Ask whether the guest wants human review. If accepted, create a policy/manual-review Task with the original request, missing evidence, system reason and guest statement attached.

## 4. Initial object states after the guest decision

| Guest decision | Ticket | RefundCase | Initial Task |
|---|---|---|---|
| Accept FULL/PARTIAL quote | `SUBMITTED` | `PENDING_VERIFICATION` | `REFUND_VERIFICATION / OPEN` |
| Authorize human review | `SUBMITTED` | `POLICY_REVIEW_REQUIRED` or `MANUAL_REVIEW` | `REFUND_POLICY_REVIEW / OPEN` |
| Decline and cancel | Not created | Not created | Not created |
| NON_REFUNDABLE, no dispute | Not created | Not created | Not created |

## 5. Task state transitions

| Task status | Staff-facing label | Meaning |
|---|---|---|
| `OPEN` | 待接单 | Created; no staff acceptance yet |
| `ACCEPTED` | 已接单 | A staff member has accepted responsibility |
| `IN_PROGRESS` | 处理中 | Work is underway |
| `BLOCKED` | 处理受阻 | Work cannot proceed without coordination |
| `PENDING_REVIEW` | 待复核 | Work is submitted for review |
| `COMPLETED` | 已完成 | Required execution evidence is complete |
| `CANCELLED` | 已取消 | Task was cancelled under an allowed transition |

The UI only offers valid next transitions. Completing a refund task requires structured evidence; a summary alone is insufficient. The UI must show which fields are missing and what source document is required.

- `REFUND_VERIFICATION`: paid amount, prior refunded amount, refundable amount, currency, verification reference and conclusion. If the case is manual review, an explicit override reason is also mandatory.
- `REFUND_POLICY_REVIEW`: historical policy ID/version, archived source reference and review conclusion. Current policy must not be substituted for missing historical evidence.

## 6. Ticket status projection

For Tickets with linked Tasks, Task state is the operational source of truth:

| Linked Task aggregate | Ticket projection |
|---|---|
| All Tasks `OPEN` | `SUBMITTED` |
| Any Task `ACCEPTED`, none later | `ASSIGNED` |
| Any Task `IN_PROGRESS` or `PENDING_REVIEW` | `PROCESSING` |
| Any Task `BLOCKED` or `CANCELLED` | `ESCALATED` |
| All Tasks `COMPLETED` | `PROCESSING`, pending final business confirmation |

Task completion does not mean the guest's issue is resolved or that money has arrived. Task-backed Tickets do not expose a duplicate free-form status editor. A Ticket becomes `RESOLVED` only after the business outcome is recorded and communicated.

## 7. Refund execution and closure

1. **Financial verification**: staff evidence must match the booking/payment snapshot and the accepted quote. For manual-review cases, staff must provide an explicit reason for any changed amount.
2. **Pending final confirmation**: completing `REFUND_VERIFICATION` moves RefundCase to `VERIFICATION_COMPLETED_PENDING_MANUAL_CONFIRMATION`; Ticket remains `PROCESSING`.
3. **Human approval**: an authorized demo staff action moves the case to `APPROVED_FOR_MANUAL_REFUND`. This records approval only; it does not call a payment API.
4. **External refund record**: after the operator completes the refund outside EES, they enter the actual amount and payment-channel reference. RefundCase moves to `REFUND_RECORDED`.
5. **Guest notification and closure**: only after the refund record or final rejection outcome is recorded and communicated may the Ticket be marked `RESOLVED`.

## 8. Guest follow-up and audit

A repeat question must read the latest owner-authorized RefundCase/Ticket state, not infer progress from Ticket status alone. The response includes:
- current business state and what happens next;
- original quote and guest acceptance/dispute;
- policy-review and finance-verification conclusions;
- actual refund amount/reference only after `REFUND_RECORDED`.

Ticket metadata/description and append-only RefundEvent/TaskEvent records must preserve the original request, quoted decision, guest choice, dispute/handoff reason, staff evidence and timestamps. Do not expose raw internal metadata, staff-only notes or another guest's records.

## 9. Scenario-based acceptance matrix

| Scenario | Expected guest response | Ticket/Task creation |
|---|---|---|
| Check-in time has passed | Explain no self-service refund; offer exceptional human review | None unless guest requests human review |
| Within non-refundable policy window | Explain rule and amount (zero) | None unless guest disputes |
| Full refund | Show paid/prior refund/penalty/refundable amount; ask consent | Only after acceptance |
| Partial refund | Show fee rate, penalty and net refundable amount; ask consent | Only after acceptance |
| Guest accepts quote | Confirm accepted amount and next verification step | Refund Ticket + finance Task |
| Guest rejects quote | Preserve objection and route to human review | Only after explicit handoff |
| Historical policy snapshot missing | Explain no reliable calculation; ask whether to transfer | Only after explicit handoff |
| Policy/payment evidence conflicts | Fail closed; no invented amount | Human review only after authorization |
| Guest cancels before confirmation | Confirm request stopped | No Ticket/Task |
| Staff evidence incomplete | Explain missing evidence; keep Task in current state | No false completion |
| Staff verification complete | Say verified, pending approval; not paid | Ticket remains PROCESSING |
| External refund recorded | Show actual amount/reference | Resolve Ticket after guest update |

## 10. Scope boundary

This is a synthetic-data workflow. EES does not connect to a real PMS/OTA or payment gateway, does not cancel a real booking and does not move money. `REFUND_RECORDED` is an operator-entered record of an external action, not a payment API execution result.
