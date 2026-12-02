# Receivables and payment reminders (E2)

Status: **implemented in the engine** (migrations `0036_receivables`, `0044_receivable_plans` (N6 plans),
`0037_tenant_controller_v18`). Product design: `request-engine-app/docs/planes/
agente-de-equipo-y-cobros.md` §5 (owner, 2026-11-12). Owner module: `receivables`.
Guarantee: `INV-RECEIVABLE-001`. Proof: `tests/e2e/test_receivables_http.py`.

The engine records what a patient owes the business (as the business's billing system
reports it) and reminds the patient; it never charges, never marks anything paid from a
chat, and never creates a patient.

## Capabilities (policy v18, all operational and delegable)

| capability | who | risk for an AGENT |
|---|---|---|
| `receivables.ingest` | the billing system's INTEGRATION principal | unclassified (agents never ingest) |
| `receivables.read` | staff (list, detail, reminder policy) | read |
| `receivables.read_own` | the patient assistant (standing grant) with `X-RE-Inbound-Contact` | read |
| `receivables.manage` | staff: mark paid, cancel, record an opt-out | external_commitment |
| `receivables.configure` | owner/administración: reminder policy and payment domains | reversible_write |

The patient assistant's **only** new standing grant is `receivables.read_own` (plus the
`channels.attest_inbound_contact` it already has). Staff operations reach the agent only
through each person's delegation (`staff-delegation-via-agent.md`).

## Operations

| operationId | method / path | capability |
|---|---|---|
| `receivables_upsert` | `PUT /v1/receivables/{external_ref}` + `Idempotency-Key` | `receivables.ingest` |
| `receivables_list` | `GET /v1/receivables?status=&party_id=&unresolved=&due_from=&due_to=&after=&limit=` | `receivables.read` |
| `receivables_read` | `GET /v1/receivables/{receivable_id}` | `receivables.read` |
| `receivables_list_mine` | `GET /v1/receivables/mine?limit=` + `X-RE-Inbound-Contact` | `receivables.read_own` |
| `receivables_mark_paid` | `POST /v1/receivables/{receivable_id}/mark-paid` `{expected_revision, note?}` + `Idempotency-Key` | `receivables.manage` |
| `receivables_cancel` | `POST /v1/receivables/{receivable_id}/cancel` `{expected_revision, note?}` + `Idempotency-Key` | `receivables.manage` |
| `receivables_reminder_opt_out_set` | `PUT /v1/receivables/reminder-opt-outs/{party_id}` `{opted_out}` + `Idempotency-Key` | `receivables.manage` |
| `receivables_reminder_policy_read` | `GET /v1/receivables/reminder-policy` | `receivables.read` |
| `receivables_reminder_policy_replace` | `PUT /v1/receivables/reminder-policy` + `Idempotency-Key` | `receivables.configure` |

### Ingestion (`receivables_upsert`)

```json
{
  "customer": {"party_id": "…", "cedula": "001-1234567-8", "phone": "+18095550101", "email": "a@b.do"},
  "amount": "1500.00",
  "currency": "DOP",
  "concept": "Consulta del 3 de noviembre",
  "due_date": "2026-11-20",
  "status": "pending",
  "payment_url": "https://cobros.mipasarela.do/r/abc"
}
```

* `external_ref`: `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`, unique per business.
  `Idempotency-Key` is required like every engine command (the same key with another
  body is `409`); beyond it the PUT is naturally idempotent because the body is the
  whole truth: a new reference → `201`; the same body again (any key) → `200` with
  `X-RE-Receivable-Changed: false` (no revision, no new plan); a different body → `200`,
  `revision + 1`, plan rebuilt.
* `customer`: at least one key. Resolution order `party_id`, `cedula` (11 digits,
  active cédula document), `phone` (E.164; an active own `phone` or `whatsapp` contact
  point), `email`; a key resolves only when **exactly one** active Party of this business
  matches. Otherwise `resolution = "unresolved"`, `party_id = null`, stored and **never
  reminded** (staff see it with `unresolved=true`). Nothing is created.
* `amount` > 0 with ≤ 2 decimals (string in responses); `currency` ISO 4217; `concept`
  1-140 characters, short and non-clinical; `status` `pending | paid | cancelled`.
* `payment_url`: optional; `https`, default port, no credentials, host equal to or a
  subdomain of a domain in the policy's `allowed_payment_domains` (none by default) →
  otherwise `422 payment_url_not_allowed`.
* `paid` / `cancelled` (from the integration or staff) stop every reminder not yet sent,
  including a task already written but still pending.

Response `ReceivableView`: `receivable_id, external_ref, party_id, party_display_name,
resolution, amount, currency, concept, due_date, status, status_source (integration |
staff), payment_url, revision, created_at, updated_at, settled_at, planned_notices
[{purpose, due_at}]`.

### Holder read (`receivables_list_mine`)

Pending receivables of the Parties the sender currently **is** (possession-verified own
contact point, like `appointments_list_mine` `holder_contact`); Representations do not
open someone else's debts. Without the header `400 inbound_contact_required`; header
without `channels.attest_inbound_contact` `403 capability_required`. Items:
`receivable_id, concept, amount, currency, due_date, payment_url, overdue`.
`Cache-Control: no-store`.

### Reminder policy

Body: `expected_revision` (0 the first time), `enabled` (true), `days_before` (3; 0-30,
0 = none), `on_due_date` (true), `overdue_every_days` (3; 1-30), `overdue_max` (1; 0-10),
`send_local_time` ("09:00"), `timezone` (null), `allowed_payment_domains` ([] , ≤ 20).
View adds `effective_timezone` = policy timezone, else the organization's default
timezone, else the quiet-hours timezone, else `America/Santo_Domingo`. A policy change
applies to receivables ingested or changed afterwards; disabling it stops every reminder
not yet sent (checked at send time).

## Reminders

For a pending, resolved, not opted-out receivable the plan is (each at
`send_local_time` in the effective timezone, only moments still ahead):

| purpose | when |
|---|---|
| `payment_due_soon` | `due_date − days_before` (if > 0) |
| `payment_due_today` | `due_date` (if `on_due_date`) |
| `payment_overdue` | `due_date + k·overdue_every_days`, k = 1…`overdue_max` |

Since migration `0039` the plan is one Communications notification occurrence
(`notification-programs.md`): program `receivables.payment_reminders`, subject
`Receivable` + receivable id, generation = receivable revision, anchor = the due date's
local midnight; steps as in the table above with a 1-day delivery window and a 10-minute
dispatch spread. Each step is a ScheduledAction `communications/notification_step.fire`
v1. At its moment Communications asks Receivables again (`PostgresReceivableDueCheck`,
locks the receivable: still pending, same revision, Party active, policy enabled, not
opted out; otherwise the step is skipped with that reason) and writes one
CommunicationTask:

* `purpose` = `template_key` = the step purpose (organization channel purposes: an
  organization row can switch one off or order channels; quiet hours apply at dispatch);
* `source_kind = "ReceivableNotice"`, `source_id` = step id, dedupe
  `receivable-notice:{step_id}:v1`, `expires_at` = planned moment + 1 day;
* `render_context` keys: `concept`, `amount` (string, e.g. `"1500.00"`), `currency`,
  `due_date` (ISO date), `payment_url` (nullable), `patient_name`, plus `receivable_id`
  and `timezone` (used by quiet hours).

Stopping: paid/cancelled/unresolved/re-planned/opt-out stop the occurrence **in the same
transaction** as the receivable change: planned steps and their actions are cancelled and
a still-pending task is cancelled with its dispatch action. Notices planned before 0039
(`receivable_notices`) drain through their legacy `receivables/payment_notice.send` v1
actions and `receivable.notices_withdrawn.v1` withdrawal.

## Errors

`404 receivable_not_found`, `404 party_not_found`, `409 receivable_revision_conflict`
(`details.current_revision`), `409 receivable_not_pending`, `409
reminder_policy_revision_conflict`, `422 receivable_invalid`, `422
payment_url_not_allowed`, `403 capability_required`.

## Integration key (how a business creates one)

The existing integration governance, with the owner's session (tenant-control grants
held since v1):

1. `POST /v1/integrations` (`integration_provision`) `{identity_authority_id (workload
   authority), credential_expires_at, provenance_reference}` + `Idempotency-Key` → the
   `workload_token` once (`Cache-Control: no-store`).
2. `PUT /v1/integrations/{id}/authority` (`integration_manage_authority`)
   `{expected_authority_revision, desired_capabilities: ["receivables.ingest"],
   provenance_reference}` (capped at the owner's delegable grants: needs v18).
3. `PUT /v1/integrations/{id}/status` `{expected_revision, target_status: "active"}`.
4. The billing system calls `PUT /v1/receivables/{ref}` with `Authorization: Bearer
   <workload_token>` and `X-RE-Organization-ID`. Rotate with
   `POST /v1/integrations/{id}/credentials:rotate`; suspend/revoke with
   `integration_suspend` / `integration_revoke_command`.

## Not done / limits

* The opt-out is the client's `billing` preference in Communications since 0041
  (`notification-programs.md` N2): the client can opt out by chat
  (`communications_preference_set_mine`), staff through this API or
  `communications_preference_set`; legacy `receivable_reminder_opt_outs` rows still count
  while no explicit billing choice exists.
* No staff re-link of an unresolved receivable to a Party: the integration re-sends with
  a resolvable key (or staff register the contact point first).
* Policy changes do not re-plan receivables already planned (the occurrence froze its
  steps). A stored `notification_programs` row for `receivables.payment_reminders`
  overrides the policy ladder or switches it off for new plans (no HTTP surface yet).
* No payment processing, no partial payments, no currency conversion.

## Recurring charge plans (N6, migration 0044)

Design: `request-engine-app/docs/planes/notificaciones-genericas.md` §2.3. Guarantee
`INV-RECEIVABLE-PLAN-001`. Proofs: `tests/e2e/test_receivable_plans_http.py`,
`tests/unit/test_receivable_recurrence.py`.

A plan is amount / currency / concept / optional payment link for one client, with an
RRULE (subset) and a start date. It generates **one ordinary receivable per period**
(everything above applies to it: reminders, mark paid, cancel, holder read):
`external_ref = plan:{plan_id}:{YYYYMMDD}`, `due_date` = the period date, `plan_id` +
`plan_occurrence` unique (idempotent generation), status `pending`, `status_source`
`integration` (plan from the billing integration) or `staff`.

* **RRULE subset**: `FREQ=WEEKLY|MONTHLY|YEARLY`; `INTERVAL` 1-52; `BYDAY=MO,…` (weekly
  only; default the start weekday); `BYMONTHDAY` 1-31 (monthly / yearly; default the start
  day; a month without that day bills on its **last day**); at most one of `COUNT` 1-500
  or `UNTIL=YYYYMMDD` (inclusive). YEARLY repeats the start month. Anything else → `422
  receivable_invalid`. The plan stores the canonical rule (e.g. `FREQ=MONTHLY;BYMONTHDAY=31;COUNT=10`).
* **Generation**: every period whose date is within **45 days** of the business's local
  today (reminder policy timezone) is generated at once (creation / resume) and then by
  ScheduledAction `receivables/plan.generate` v1 (payload `{plan_id}`, subject
  `ReceivablePlan`) at the local midnight 45 days before the next period. Each generated
  receivable gets its payment-reminder occurrence immediately. When the rule is exhausted
  the plan becomes `completed`. `start_date` cannot be before today (no back-billing);
  periods that fall while paused are not billed on resume.
* **States**: `active → paused → active`, `active | paused | completed → cancelled`
  (cancel optionally cancels the plan's pending receivables and their reminders).

| operationId | method / path | capability | body |
|---|---|---|---|
| `receivables_plan_create` | `POST /v1/receivables/plans` + `Idempotency-Key` | `receivables.manage` | `{party_id, amount, currency, concept, rrule, start_date, payment_url?}` → `201` |
| `receivables_plan_upsert` | `PUT /v1/receivables/plans/by-ref/{external_ref}` + `Idempotency-Key` | `receivables.ingest` | `{customer, amount, currency, concept, rrule, start_date, payment_url?, status = active \| paused \| cancelled}` → `201` new / `200` (`X-RE-Plan-Changed: true\|false`) |
| `receivables_plans_list` | `GET /v1/receivables/plans?party_id=&status=&limit=` | `receivables.read` | — |
| `receivables_plan_read` | `GET /v1/receivables/plans/{plan_id}` | `receivables.read` | — |
| `receivables_plan_pause` | `POST /v1/receivables/plans/{plan_id}/pause` + `Idempotency-Key` | `receivables.manage` | `{expected_revision}` |
| `receivables_plan_resume` | `POST /v1/receivables/plans/{plan_id}/resume` + `Idempotency-Key` | `receivables.manage` | `{expected_revision}` |
| `receivables_plan_cancel` | `POST /v1/receivables/plans/{plan_id}/cancel` + `Idempotency-Key` | `receivables.manage` | `{expected_revision, cancel_pending = false}` |

View `ReceivablePlanView`: `plan_id, external_ref, party_id, party_display_name,
resolution, amount (string), currency, concept, payment_url, rrule (canonical),
start_date, status, generated_through, next_occurrence, revision, created_at,
updated_at`. List: `{items: [...]}`.

Integration upsert: the customer resolves like `receivables_upsert` (unresolved plans
generate unresolved receivables, never reminded); the same body again changes nothing; a
changed amount / concept / link / customer applies to periods generated afterwards
(`revision + 1`); a different `rrule` or `start_date` → `409
receivable_plan_schedule_immutable` (create another plan); `status` moves the plan like
pause / resume / cancel (without cancelling pending receivables).

Errors: `404 receivable_plan_not_found`, `404 party_not_found`, `409
receivable_plan_revision_conflict` (`details.current_revision`), `409
receivable_plan_state_conflict` (`details.status`), `409
receivable_plan_schedule_immutable`, `422 receivable_invalid`, `422
payment_url_not_allowed`, `403 capability_required`.

Authority: no new capability (policy v19 unchanged for N6): staff use
`receivables.manage` / `receivables.read` (the agent only under a staff delegation;
`receivables.manage` is `external_commitment`), the billing integration
`receivables.ingest`. The patient assistant gets nothing new (it still reads the
generated pending amounts with `receivables.read_own`).
