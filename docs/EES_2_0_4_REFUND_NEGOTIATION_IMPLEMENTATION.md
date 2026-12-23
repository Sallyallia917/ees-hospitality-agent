# EES 2.0.4 — Refund Negotiation Domain Implementation

## Scope

This iteration adds a persistent negotiation record for the case where a guest rejects a human-proposed refund solution. It is a domain service, not a complete conversation or staff-workbench integration.

## Data model

- `refund_negotiations`: one negotiation round under a RefundCase, with sequential `negotiation_no`, opening actor/reason and status.
- `refund_negotiation_events`: append-only event stream. Events retain actor, referenced Quote, idempotency key, payload and timestamp.
- A partial unique index permits at most one OPEN negotiation per RefundCase.
- Event update/delete triggers enforce append-only history.

## Business rules enforced

1. A negotiation can only be opened against a Quote belonging to the same RefundCase and already marked DECLINED.
2. Replaying the opening idempotency key returns the original negotiation.
3. At most one negotiation round may remain OPEN for a RefundCase.
4. Every staff counter-offer must reference a Quote belonging to the same RefundCase, with status PRESENTED.
5. Each subsequent staff offer must reference a strictly newer Quote version. Material amount/term changes therefore require a new Quote through QuoteService, with its change reason.
6. A guest rejection or counter-proposal is recorded as an independent event and leaves negotiation OPEN; it does not terminate the discussion.
7. An acceptance must reference the latest staff offer, and QuoteService must already have recorded that Quote as ACCEPTED. Negotiation acceptance is not payment execution.
8. Closing without agreement requires an actor, reason and idempotency key.
9. Negotiation events cannot be updated or deleted.

## API surface

- `create_negotiation(refund_case_id, declined_quote_id, actor_id, reason, idempotency_key)`
- `record_offer(negotiation_id, quote_id, actor_id, summary, idempotency_key)`
- `record_response(negotiation_id, response_type, actor_id, message, idempotency_key, quote_id=None)`
- `close_negotiation(negotiation_id, actor_id, reason, idempotency_key)`
- `get`, `list_by_case`, `list_events`

## Validation

Automated tests cover declined-quote entry, idempotent opening, sequential Quote version enforcement, rejected response remaining open, acceptance gated by QuoteService acceptance, close audit and append-only event protection.

## Explicit limitations

- Not connected to ConversationOrchestrator, guest chat, staff workbench or Task creation.
- No production RBAC; actor IDs are audit fields, not authenticated identities.
- Does not itself create or modify Quote versions, decide negotiation outcomes, approve exceptional refunds or execute payments.
- No real payment gateway, channel reconciliation or cumulative refund concurrency control.
- No real database migration has been run in a user environment. New negotiation tables are created by the service when initialized after RefundCase and Quote tables exist.
