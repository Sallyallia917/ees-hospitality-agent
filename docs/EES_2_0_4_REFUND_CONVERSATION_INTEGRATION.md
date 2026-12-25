# EES 2.0.4 — Refund Conversation Integration

## Scope

This increment connects authenticated guest follow-up messages to the first-version Appeal and Negotiation domain services through `ConversationOrchestrator`. It does not complete the staff-side workflow or payment execution path.

## Runtime wiring

- `app.py` initializes `RefundCaseService`, `QuoteService`, `RefundAppealService`, and `RefundNegotiationService` against the configured ticket database.
- `RefundConversationHandler` is injected into `ConversationOrchestrator`.
- The refund submission and manual-review handoff paths retain `active_refund_case_id` and `active_refund_ticket_id` in dialogue context.
- `default_context()` defines and resets these references when dialogue/authentication state is cleared.

## Appeal conversation path

1. A guest message containing an appeal marker is considered only when the dialogue has an active RefundCase reference.
2. The handler verifies the authenticated principal and checks that the RefundCase belongs to that guest.
3. The case must be in `REJECTED` state.
4. The guest's statement is recorded as a conversation-sourced, explicitly `UNVERIFIED` statement and as a fact payload. The system does not label it verified evidence.
5. A deterministic fingerprint-derived idempotency key prevents duplicate submissions of the same statement.
6. The reply confirms submission but makes no promise of approval or refund execution.

## Negotiation conversation path

1. A guest message requesting further negotiation is considered only for an owner-scoped active RefundCase.
2. The handler checks the latest Quote belonging to that case.
3. Negotiation can start only if the latest Quote is already marked `DECLINED`.
4. The handler creates/reuses the negotiation round and appends the guest's counter-proposal as an event.
5. Repeated or subsequent counter-proposals append to the existing OPEN negotiation; they do not close it.
6. A staff proposal still has to be represented by a new Quote version through QuoteService, and user acceptance must be recorded against that Quote.

## Validation

Tests cover orchestrator routing, owner isolation, appeal state gating, duplicate appeal replay, negotiation gating on a declined Quote, and counter-proposal event creation. The current branch's full Push and PR test workflows passed on commit `fd931b66d6273fb2964e1264de009b747a77b59e`.

## Explicit limitations

- Staff workbench does not yet create/present new Quotes or manage negotiation rounds.
- The existing initial refund conversation still uses its legacy in-context calculation/confirmation path; QuoteService is not yet the end-to-end source of truth for that initial guest quote.
- Appeal and Negotiation do not yet auto-create Tasks; staff review/response is not end-to-end wired.
- Guest-submitted statements are unverified; file upload, evidence verification and staff evidence review remain future work.
- Context references are session/dialogue state, not a durable cross-device recovery mechanism. The durable case/ticket records remain the source of truth.
- No production RBAC, notification outbox, payment channel, reconciliation or real refund execution is included.
- No user database migration or browser acceptance has been performed in this increment.
