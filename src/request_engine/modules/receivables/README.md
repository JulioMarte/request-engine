# Receivables module

Owns what a patient owes a business, as the business's billing system reports it, and
when to remind them (design `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md`
§5). It processes no payment. Contract: `docs/architecture/receivables.md`; guarantee
`INV-RECEIVABLE-001`.

## Surfaces

| layer | file | what |
|---|---|---|
| domain | `domain/reminders.py` | value rules, reminder policy, the relative reminder ladder, payment-link allowlist |
| application | `application/commands.py`, `errors.py` | commands/queries and ports |
| adapters | `adapters/db/receivable_commands.py` | ingestion, settle, policy, opt-out (one transaction each) |
| | `adapters/db/customer_resolution.py` | resolution to existing Parties only |
| | `adapters/db/receivable_state.py` | shared reads and the (re)plan: opens/stops the Communications occurrence |
| | `adapters/db/receivable_due_check.py` | «still due?» for each reminder step (`SubjectDueCheck` for `Receivable`) |
| | `adapters/db/receivable_reader.py` | staff and holder reads |
| | `adapters/db/receivable_notice_work.py` | legacy send step for notices planned before 0039 |
| contracts | `contracts/notices.py` | program key and source kinds; legacy ScheduledAction / outbox fact |
| api | `api/` | HTTP operations (`receivables_*`) |

Dependencies: `communications.contracts.notification_programs` (N1,
`docs/architecture/notification-programs.md`): the reminder plan is a Communications
occurrence opened/stopped in the receivable's own transaction; the scheduler is injected
by the HTTP composition and the due check registered by `bootstrap/worker.py`. The legacy
worker step (`entrypoints/worker/receivable_notice_events.py`) only drains notices planned
before 0039. Party tables are read in SQL only to resolve customers and holders (no Party
is ever written here).

Lock root: the receivable row (`FOR UPDATE`) for ingestion, settle, opt-out and the step
due check; occurrence/step rows and tasks after it. No network I/O inside a transaction.

## Recurring charge plans (N6, migration 0044)

`domain/recurrence.py` (RRULE subset), `application/plans.py`,
`adapters/db/receivable_plans.py` (commands, reads, the `receivables/plan.generate` v1
ScheduledAction), `api/plan_routes.py` (`receivables_plan_create|upsert|read|pause|resume|
cancel`, `receivables_plans_list`). Each period is an ordinary receivable
(`external_ref = plan:{plan_id}:{YYYYMMDD}`) with its reminders; contract and limits in
`docs/architecture/receivables.md`. The billing opt-out is the client's Communications
`billing` preference since 0041 (`contracts/communication_preferences.py`).
