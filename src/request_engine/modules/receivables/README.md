# Receivables module

Owns what a patient owes a business, as the business's billing system reports it, and
when to remind them (design `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md`
§5). It processes no payment. Contract: `docs/architecture/receivables.md`; guarantee
`INV-RECEIVABLE-001`.

## Surfaces

| layer | file | what |
|---|---|---|
| domain | `domain/reminders.py` | value rules, reminder policy, the notice plan, payment-link allowlist |
| application | `application/commands.py`, `errors.py` | commands/queries and ports |
| adapters | `adapters/db/receivable_commands.py` | ingestion, settle, policy, opt-out (one transaction each) |
| | `adapters/db/customer_resolution.py` | resolution to existing Parties only |
| | `adapters/db/receivable_state.py` | shared reads and the (re)plan |
| | `adapters/db/receivable_reader.py` | staff and holder reads |
| | `adapters/db/receivable_notice_work.py` | the worker's send step |
| contracts | `contracts/notices.py` | ScheduledAction / outbox fact consumed by the worker |
| api | `api/` | HTTP operations (`receivables_*`) |

Dependencies: none on other business modules. The worker
(`entrypoints/worker/receivable_notice_events.py`) composes the send step with
Communications' `contracts/payment_notices.py`; Party tables are read in SQL only to
resolve customers and holders (no Party is ever written here).

Lock root: the receivable row (`FOR UPDATE`) for ingestion, settle, opt-out and the send
step; notice rows after it. No network I/O inside a transaction.
