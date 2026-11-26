# Notification purposes, programs, preferences, senders (N0-N3, N6)

Status: **N0 and N1 implemented** (payment reminders, appointment reminders, attendance
requests, the unanswered-attendance call and follow-up recalls run on the scheduler).
Migrations `0038_notification_purposes`, `0039_notification_programs`,
`0040_appointment_programs`. Product design:
`request-engine-app/docs/planes/notificaciones-genericas.md` (owner, 2026-11-12).
Owner module: `communications`. Guarantees: `INV-NOTIFICATION-PURPOSE-001`,
`INV-NOTIFICATION-PROGRAM-001`. Proofs: `tests/db/test_notification_purpose_catalog.py`,
`tests/db/test_notification_program_scheduler.py`, `tests/e2e/test_receivables_http.py`,
`tests/modules/communications/test_purpose_catalog.py`,
`tests/modules/communications/test_notification_program.py`.

Rule of thumb (design §2): the domain (appointments, receivables, subscriptions) decides
**when something is due and when to stop**; Communications decides **whether, how, by
which channel and with which words**; apps/channels only delivers.

## N0 — the purpose catalog as data

Source of truth: `src/request_engine/modules/communications/domain/purpose_catalog.py`.
One entry per purpose with:

| field | meaning today |
|---|---|
| `key` | e.g. `payment_overdue` |
| `category` | `transactional` (not switchable by the patient, N2) / `billing` / `reminders` / `promotional` (none yet) |
| `priority` | 0-100, lower = more urgent; informational until the N2 daily cap/digest |
| `default_channels` | ladder when nothing else names one (`whatsapp, sms, email` sentinel; `whatsapp` for consent and queue notices) |
| `allowed_channels` | what an organization row may order (all five today; N3 narrows) |
| `replyable`, `reply_kind` | `reservation` / `payment` / `consent` / null: how channels links a reply today |
| `quiet_hours` | `shift` (deadline-aware), `always_shift`, `expire` (reserved, unused, rejected by a test until dispatch implements it) |
| `render_context_schema` | JSON Schema (open object) of the task's `render_context` |

Projections (each checked by a test, none hand-maintained):

* `request_engine.notification_purposes` — global read-only reference table (app login
  `SELECT` only; rows change only by migration). `organization_channel_policies.purpose`
  is a foreign key to it (the CHECK list is gone). The render schemas are not stored in
  PostgreSQL.
* **`docs/contracts/notification-purposes.json`** — the committed contract for
  apps/channels: `{schema_version: 1, owner, description, purposes: [...]}`. Regenerate
  with `uv run python scripts/dev/export_notification_purposes.py` (`--check` fails when
  stale).
* **`GET /v1/communications/purposes`** — operationId `communications_purposes_list`,
  capability `communications.read_configuration` (query, no Party authority, no
  idempotency, `Cache-Control: no-store`). Response `{schema_version, purposes}` with
  exactly the JSON contract's items.

Behavior change in N0 (deliberate, additive): `PUT|GET
/v1/communications/channel-policies/{purpose}` now accepts every catalog purpose (20);
before, its path enum was a stale copy of the first 10, so queue and payment purposes
could not be configured over HTTP although the command and the database accepted them.

Adding a purpose: one catalog entry, one migration row in `notification_purposes`,
regenerate the JSON; apps/channels then picks it up from the contract.

## N1 — one scheduler of relative ladders

Contract for other modules: `communications/contracts/notification_programs.py`.
Implementation: `communications/adapters/db/notification_scheduler.py`; pure expansion:
`communications/domain/notification_program.py`.

* **Program** = ordered steps (cap 12; the design's "about six" plus room for the
  receivables policy range). A step: `purpose` (catalog), `offset_days` + optional
  `local_time` (wall clock on the anchor's local day) or `offset_minutes` (exact),
  `expires_after` (null = until the anchor), `optional` (fatigue-guarded), `template_key`
  (defaults to the purpose), `dispatch_spread` (anti-ban, ≤ 1 h). No branches or loops.
* **Stored business program** (`notification_programs`, PK organization + `program_key`):
  when present it replaces the domain's default steps, or `enabled = false` switches the
  program off (the occurrence is recorded `stopped / program_disabled`). No HTTP surface
  yet (N2/N6 add one); absent row = the domain default.
* **Occurrence** (`notification_occurrences`): subject `source_kind` + `source_id`,
  `program_key`, `generation` (the subject's revision), anchor instant + timezone,
  recipient Party, task identity (`task_source_kind`, `task_dedupe_prefix`), a
  render_context snapshot and the frozen program. One active occurrence per subject and
  program (partial unique index). Status `active -> stopped | completed`.
* **Step** (`notification_steps`): `planned -> created | skipped | cancelled`, with
  `skip_reason` and `communication_task_id`; `sender_hint` (N3 seam, unused).
* ScheduledAction **`communications/notification_step.fire` v1**, payload `{step_id}`,
  dedupe `communications:notification-step:{step_id}:v1`, at the step's due instant.

`NotificationScheduler` (in the caller's transaction; the caller already holds its domain
root lock):

* `open_occurrence(tx, OccurrenceRequest) -> occurrence_id` — same generation = replay
  (nothing added); older generations (active, or completed with a still-pending task)
  are stopped `superseded` in the same transaction; steps whose instant is not ahead, or
  whose window is already closed, are not planned.
* `stop_occurrences(tx, organization_id, source_kind, source_id, reason) -> int` — planned
  steps and their fire actions cancelled, still-pending tasks of created steps cancelled
  (with their dispatch actions), occurrence `stopped` with the reason.
* `planned_steps(tx, organization_id, source_kind, source_ids)`.

Step fire (one Communications transaction, no provider I/O): fence → read step → the
owner's **`SubjectDueCheck`** registered for the occurrence's `source_kind` (it locks the
domain root, the same root the domain's own stop locks first) → lock the step → skip
reasons in order: the owner's reason, `window_closed`, the `PreferenceCheck` seam (N2,
none wired), `fatigue_limited` (optional steps only: tasks created today for the
recipient across every program and purpose ≥ 5, the escalation default), then
`purpose_disabled` (organization row off), `recipient_unavailable`, `dedupe_conflict`;
otherwise the task is written (dedupe `{task_dedupe_prefix}:{step_id}:v1`, source
`task_source_kind` + step id, `not_before = null`, `expires_at` = step window) with its
first `dispatch_task` at now + the step's spread (never reaching `expires_at`). The task
then follows the ordinary dispatch path: quiet hours, organization channel policy,
escalation, reconciliation. A completed fire marks the occurrence `completed` when no
step remains planned.

Lock order: domain root → occurrence/step rows → tasks. The fire takes the
ScheduledAction fence, then the domain root (inside the due check), then the step. A
domain stop never touches a leased fire action (it only cancels `pending` ones), so the
two serialize on the domain root: proven by
`test_the_fire_waits_for_a_concurrent_domain_change_and_then_skips`.

### Payment reminders on the scheduler (receivables)

`docs/architecture/receivables.md` keeps the API and policy semantics. Mapping:

| receivables policy | program step |
|---|---|
| `days_before = N > 0` | `payment_due_soon`, `offset_days = -N` |
| `on_due_date` | `payment_due_today`, `offset_days = 0` |
| `overdue_every_days = E`, `overdue_max = M` | `payment_overdue`, `offset_days = k·E`, k = 1..M |
| `send_local_time` | `local_time` of every step |
| (fixed) | `expires_after = 1 day`, `dispatch_spread = 10 min` |

Program key `receivables.payment_reminders`; subject `Receivable` + receivable id;
generation = receivable revision; anchor = local midnight of `due_date` in the effective
timezone. Task identity is unchanged: `source_kind = ReceivableNotice`, `source_id` = step
id, dedupe `receivable-notice:{step_id}:v1`, `template_key` = purpose, render_context
keys unchanged (`concept, amount, currency, due_date, payment_url, patient_name,
receivable_id, timezone`, read fresh by the due check). Paid / cancelled / unresolved /
opted-out / re-planned now stop **in the same transaction** as the receivable change (no
outbox round trip). The receivable's `planned_notices` view reads the planned steps.

Legacy drain (expand → migrate → contract): `receivable_notices` rows planned before
0039 keep their `receivables/payment_notice.send` v1 actions, their outbox withdrawal and
their old code path (`receivable_notice_work.py`, `payment_notice_intent.py`,
`entrypoints/worker/receivable_notice_events.py`). Nothing new is written there. A later
migration may drop them once no `planned` legacy row remains (the furthest one is at most
due date + 300 days).

### Step options added in 0040

`ProgramStep` (contract) gained, all optional and stored on the step row / frozen program:

| field | effect |
|---|---|
| `early_spread` (≤ 1 h) | the fire action runs up to that much BEFORE `due_at` (deterministic per step id, never before planning, never late); stored as `notification_steps.fire_at` |
| `catch_up` | a step whose instant already passed at open fires now instead of being dropped |
| `open_ended` | no delivery deadline (`expires_at` NULL) |
| `channel` | the task is pinned to that one channel (`{"channels": [channel]}`); skipped `channel_disabled` when the business switched the channel off (delivery settings) |
| `unless_replied` | skipped `replied` when a reply was reported for a delivery of an earlier step (by `due_at`) of the same occurrence; `nothing_to_answer` when no earlier step's delivery reached `accepted`/`delivered` |
| `render_extra` | ≤ 8 scalar keys merged into the task's render_context (`minutes_before`, `call_after_minutes`) |
| `dedupe_key` | the task's explicit dedupe key (domains keeping historical keys) |

`OccurrenceRequest` gained `task_source_id` (default the step id), `task_not_before`
(the task records the step's `due_at` as `not_before`), `channel_policy` (the domain's
policy used as is; an organization row can still switch the purpose off) and
`sender_hint` (N3). `MAX_OFFSET_DAYS` is now 3660 (follow-up recalls up to 10 years).

Skip reasons at fire, in order: the owner's reason, `window_closed`, `channel_disabled`,
`replied` / `nothing_to_answer`, the `PreferenceCheck` (N2), `fatigue_limited`
(optional steps), then `purpose_disabled`, `recipient_unavailable`, `dedupe_conflict`.

The owner dashboard (`communications_summary_read`) counts still-planned steps of active
occurrences as `pending` / `not_attempted` at their `due_at`, so the counts keep their
pre-N1 meaning (eager appointment tasks used to be counted the same way).

### Appointments on the scheduler (0040)

`reservation_lifecycle_intent.py` (after each lifecycle fact, own transaction):

* **confirmation**: still written at once (unchanged task, dedupe
  `reservation:{id}:confirmation:{start}{subject}:v1`);
* program **`appointments.reminders`**, subject `Reservation` + reservation id, generation
  `"{start_iso}|{subject_party_id}|{subject_changed_at_iso or -}"`, anchor = start:
  * `appointment_reminder` per `reminders_before_minutes` (largest first, at most 10),
    exact offset, `early_spread = 15 min`, `render_extra.minutes_before`, dedupe
    `reservation:{id}:reminder:{m}:{start}{subject}:v1`;
  * `attendance_confirmation_request` at `attendance_request_before_minutes`, early
    spread 15 min, dedupe `reservation:{id}:attendance-request:{start}{subject}:v1`;
  * **`attendance_confirmation_call`** (new purpose, `reminders`, priority 30, default
    `voice`, reply kind `reservation`) at question + `attendance_call_after_minutes`
    (delivery settings, default 60, frozen at planning) when that is still before the
    start: `optional`, `channel = voice`, `unless_replied`,
    `render_extra.call_after_minutes`, dedupe
    `reservation:{id}:attendance-call:{start}{subject}:v1`;
  * every step expires at the start; tasks are `source_kind = Reservation`,
    `source_id` = reservation id, `not_before` = nominal instant, the service channel
    policy, template = purpose, the same render_context as before (frozen at planning);
* not confirmed / already started / no channels: `stop_occurrences(reason =
  reservation_not_live)`; cancellation: `reservation_cancelled`; no steps: `no_steps`;
  a new start or subject: new generation (old one `superseded`, its planned steps,
  fire actions and still-pending tasks cancelled);
* the stale-pending cancellation of tasks (`_cancel_stale_pending_for_reservation`) is
  unchanged: it covers tasks written eagerly before 0040 and step tasks alike.

`SubjectDueCheck` for `Reservation` = `ReservationStepDueCheck` wrapping Booking's
`PostgresAppointmentStepGuard` (Communications-owned port `AppointmentStepGuard`): locks
the Reservation `FOR UPDATE`; reasons `not_found`, `not_confirmed`, `moved`,
`subject_changed`, `started`, `inside_closure` (2026-11-25: the appointment's time sits
inside an active closed day or block of its professional and staff did not resolve it as
kept; it is not cancelled, the patient is being offered another day, so «le esperamos»
would be false. The closure fact also cancels the reminder-program tasks already written
and not yet sent, `withdraw_closed_time_reminders`). Because the lifecycle reconcile runs after Booking's commit
(Outbox), this re-check is what keeps a step from sending between a cancel/move and its
lifecycle fact.

Program **`appointments.follow_up`** (`patient_notice_intent.py`): subject
`ReservationFollowUp` + visit reservation id, generation `original` or
`restored:{released reservation id}`, anchor = the attended (check-in) instant, one step
`follow_up_due` at `offset_days = follow_up_after_days`, `catch_up`, `open_ended`,
dispatch spread 60 min, dedupe the historical `reservation:{visit}:follow-up:v1` /
`…:follow-up:restored:{released}:v1`. Due check: Booking's `FollowUpRecallGuard`
("return visit pending": `follow_up_superseded`); the dispatch-time guard stays.
`withdraw_superseded_follow_ups` also stops active follow-up occurrences
(`follow_up_superseded`); a "live recall" now includes an active follow-up occurrence.

Deliberate, documented behavior changes:

* tasks for reminders / attendance / recalls exist only from the step's moment (planned
  steps are visible in `notification_steps`; the dashboard counts them as pending);
* the early-spread offset is seeded by the step id instead of the task id (same
  window, same "never late" rule);
* a purpose switched off by the organization AFTER booking now also stops reminders not
  yet fired (skipped `purpose_disabled`); a task already written keeps delivering;
* a service policy change between two lifecycle facts with the same start and subject
  no longer re-plans (the generation froze the steps), like receivables;
* a restored recall already due records `not_before` = the fire instant (was the past
  nominal due date).

Rollout: pending eager tasks written before 0040 keep their own dispatch actions; when a
lifecycle fact re-plans the same appointment, the step for the same dedupe key reuses
it (identical render) or is skipped `dedupe_conflict` (render changed): never a second
send.

### Reply signal (apps/channels to the engine)

Through the existing signed provider-event callback (no new route, no capability):
`POST /v1/provider-events/{provider_key}/{connection_key}` with
`{"provider_event_id": "channels:<sha256(dedupe_key)[:40]>:reply_received",
"payload": {"event_type": "reply_received", "dedupe_key": "<delivery provider idempotency
key>", "delivery_id": "<uuid>", "received_at": "<ISO 8601 with offset or Z>",
"provider_message_id": "<the REPLY's message id>"}}` (exactly what apps/channels
commit 80e50b9 sends).

* At least one of `dedupe_key` / `delivery_id`; the delivery is resolved only within
  the callback's authenticated organization AND provider_key (`dedupe_key` match OR
  `delivery_id` match); unknown: durable no-op (logged).
* Recorded in `communication_replies` (one row per delivery x provider message id,
  `ON CONFLICT DO NOTHING`); the task is not changed.
* Malformed (no identity, naive or unparsable `received_at`, empty message id, bad
  delivery id): the provider event is rejected as typed poison (`reply_report_*`),
  never retried.
* HTTP answers are the callback's: `202` recorded, `200` replay of the same id and
  payload, `409 provider_event_conflict` same id with another payload (a second reply to
  the same delivery under channels' one-id-per-delivery scheme: harmless, the first
  reply already counts), `401`, `413`, `422 invalid_provider_event`.
* Payloads without `event_type` keep meaning a delivery outcome (unchanged).

### Delivery settings (voice on/off, call delay)

`GET|PUT /v1/communications/delivery-settings`: operationIds
`communications_delivery_settings_read` (`communications.read_configuration`, query
`authority_party_id`, `Cache-Control: no-store`) and
`communications_delivery_settings_replace` (`communications.configure`,
`Idempotency-Key`, body `{authority_party_id, expected_revision, channels:
{"<whatsapp|sms|email|phone|voice>": {"enabled": bool}}, attendance_call_after_minutes:
5-1440 | null}`; PUT replaces the whole document, channels not named take their
default). Both need the `operations.manage_profile` Representation of the business Party
(like quiet hours); the agent reaches them only under a staff delegation
(`communications.configure` is a delegated `reversible_write`). View: `{configured,
revision, channels: {all five: {enabled}}, attendance_call_after_minutes,
daily_cap_per_person, senders}` (`daily_cap_per_person` and `senders` are also body fields:
N2 and N3 below). Errors:
`409 revision_conflict` (`details.aggregate_kind = OrganizationDeliverySettings`,
`expected_revision`, `current_revision`), `403 capability_required` /
`operational_authority_required`, `422` validation. Absent row (revision 0): every
channel on except **voice (off)**, call delay 60.

**How the engine learns that a business has calls off:** from this document. Voice is
off by default, so the engine never creates a call task for a business until someone
switches voice on here. apps/channels must mirror its `calls_enabled` /
`confirmation_call_after_minutes` into this PUT and turn its own `sweepUnanswered` off
for that business at the same moment (both running would call twice). The ordinary
dispatch ladder does not consult the channel switches yet (only pinned steps do).

## Closure offers keep their own pacing

`closure-offers.md`: offer, answer window, call list depend on answers and on held
capacity: a small workflow with branches, not a relative ladder; forcing it into
programs would break the "no branches" limit. Unchanged.

## What other repos must change (N1)

**apps/channels**

* Regenerate its purpose module from `docs/contracts/notification-purposes.json` (new
  `attendance_confirmation_call`, reply kind `reservation`, default channel `voice`).
* A `voice` transport for engine tasks (`channel = "voice"`, `destination` = the phone
  contact point, `content.template_key = attendance_confirmation_call`,
  `render_context` = the appointment words + `call_after_minutes`).
* Mirror the owner's call switch into `communications_delivery_settings_replace` and
  stop `sweepUnanswered` for businesses whose voice is on in the engine.
* Reply signal: already sent (commit 80e50b9) with exactly the shape above.
* Appointment reminder / attendance tasks: same `source_kind`, `source_id`, dedupe,
  template and render keys as before; they are simply created at their moment.

**request-engine-agent**: no change required.

## N2 — preferences, consent and the global daily cap

Migrations `0041_communication_preferences`, `0042_tenant_controller_v19`. Guarantee
`INV-COMMUNICATION-PREFERENCE-001`. Proofs: `tests/e2e/test_communication_preferences_http.py`,
`tests/db/test_notification_program_scheduler.py` (preference at fire, daily cap).

### Data and semantics

`communication_preferences` (RLS): one row per (organization, party, category, channel),
`channel = '*'` = the whole category; `opted_in`, `consent_source`
(`patient_chat | staff | integration | import`), `consent_at` (set by the database when
the choice changes), `evidence` (≤ 500), `recorded_by_principal_id`, `revision` (an
identical choice keeps its revision and date). `category` CHECK excludes
`transactional`.

| category | default | effect of a row |
|---|---|---|
| `transactional` | always sent | no row accepted (`422 preference_category_not_switchable`) |
| `billing`, `reminders` | sent | `*` opted out → refused; a channel opted out → that channel leaves the ladder |
| `promotional` | NOT sent without an explicit opt-in (no engine purpose is promotional yet) | `*` or a channel opted in |

Applied at two points (both only for catalog purposes; purposes outside the catalog are
untouched):

* **step fire** (`PostgresPreferenceCheck`, wired in the worker): whole category
  refused → step skipped `opted_out` (promotional without consent: `no_consent`);
* **dispatch** (`prepare_dispatch`, every task: steps, confirmations, queue, closures,
  legacy notices): whole category refused or every ladder channel refused → a task never
  attempted is cancelled (`skip_reason = recipient_opted_out`, no delivery row);
  refused channels are removed from the ladder; a task already in flight continues.

### Receivables opt-out = a billing preference

`receivables_reminder_opt_out_set` (API unchanged: `PUT
/v1/receivables/reminder-opt-outs/{party_id}` `{opted_out}`) now records the client's
`billing` / `*` choice in Communications (consent source `staff`) through the contract
`communications/contracts/communication_preferences.py` (`CommunicationPreferences.
record_choice`, in the receivables transaction, with the same stop / re-plan of pending
receivables as before). Receivables decides "opted out" as: the explicit `billing`
choice when one exists (`explicit_choice`), else a legacy `receivable_reminder_opt_outs`
row (written before 0041; nothing is copied under FORCE RLS, they are read in place
until a later contract migration retires the table). A client's opt-out BY CHAT
(`preferences/mine/billing`) does not stop the receivable's occurrence: its steps are
skipped `opted_out` at fire (or by Receivables' own due check, which reads the same
explicit choice); opting back in lets the remaining planned steps fire.

### Operations

| operationId | method / path | capability | notes |
|---|---|---|---|
| `communications_preferences_list_mine` | `GET /v1/communications/preferences/mine` + `X-RE-Inbound-Contact` | `communications.preferences_read_own` | `Cache-Control: no-store` |
| `communications_preference_set_mine` | `PUT /v1/communications/preferences/mine/{category}` + `X-RE-Inbound-Contact` + `Idempotency-Key` | `communications.preferences_set_own` | body `{opted_in, channel = "*", evidence?}` (≤ 200) |
| `communications_preferences_read` | `GET /v1/communications/parties/{party_id}/preferences` | `communications.preferences_read` | staff / delegated agent |
| `communications_preference_set` | `PUT /v1/communications/parties/{party_id}/preferences/{category}` + `Idempotency-Key` | `communications.preferences_manage` | body `{opted_in, channel = "*", consent_source = "staff" \| "integration" \| "import", evidence?}` |

`{category}`: `billing | reminders | promotional | transactional` (the last always
`422`). `channel`: `* | whatsapp | sms | email | phone | voice`.

Holder rule (like `receivables_list_mine`): the Parties the attested sender currently IS
(possession-verified own contact point, active; Representations do not count). The
choice is recorded for every such Party, `consent_source = patient_chat`, `evidence =
"<channel>:<value>[ <evidence>]"`. No such Party → `404 holder_not_found`; no header →
`400 inbound_contact_required`; header without `channels.attest_inbound_contact` → `403
capability_required`.

Views: holder `{parties: [PartyPreferences]}`; staff `PartyPreferences` =
`{party_id, categories: [{category, receives, choices: [{channel, opted_in,
consent_source, consent_at, evidence, revision}]}]}` for `billing`, `reminders`,
`promotional` (`receives` = the whole category is not refused).

Errors: `404 party_not_found` (staff, unknown/inactive Party), `404 holder_not_found`,
`422 preference_category_not_switchable`, `422 preference_invalid`, `409` idempotency
key reused with another body, `403 capability_required`, delegation errors as in
`staff-delegation-via-agent.md`.

Authority (policy v19): the patient assistant's standing grants are only
`communications.preferences_read_own` + `communications.preferences_set_own` (plus the
`channels.attest_inbound_contact` it has); staff operations reach the agent only through
each person's delegation (`preferences_manage` is classified `reversible_write`).

### Global daily cap per person, with priority

Delivery settings `daily_cap_per_person` (1-20, default 5 = the former fatigue default;
`communications_delivery_settings_replace` body field, also in the view). At the fire of
an OPTIONAL step: `n` = tasks already written today for the person (every program and
purpose; database day) and `h` = planned steps of active occurrences for the same person
still due today whose purpose is MORE urgent (lower catalog `priority`); when `n + h ≥
cap` the step is skipped `fatigue_limited` (the reason name of the former guard).
Mandatory steps and ordinary tasks are never held back (the escalation fatigue guard is
unchanged). Today the only optional engine step is the unanswered-attendance call.

### Same-day digest: designed, not implemented

Collapsing several same-day notices for one person into one message (e.g. «mañana tiene
cita a las 3 y vence su factura») is NOT implemented: apps/channels cannot render a
digest yet, and collapsing in the engine without that would silently drop information.
Design for when channels can render it: at fire, the step with the most urgent purpose
of the person's same local day becomes the carrier and gets `render_context.digest_items
= [{purpose, step_id, due_at, render_context}]` for the others; those are skipped
`digested` with `communication_task_id` pointing at the carrier; only steps whose purpose
is in the same category set and both `replyable = false` or the same `reply_kind` may
merge (a reply must still link to one subject); channels must declare support (a
delivery-settings flag) before the engine merges anything.

## N3 — the sender per category / purpose

Migration `0043_notification_senders` (occurrence `sender_hint`; step and task columns
exist since 0039). Proofs: `tests/db/test_notification_program_scheduler.py` (rules,
explicit caller, dispatch), `tests/e2e/test_delivery_settings_http.py`,
`tests/modules/communications/test_webhook_delivery_provider.py`.

* **Configuration**: `senders` in the delivery settings document
  (`communications_delivery_settings_replace`, `communications.configure`; the agent only
  under a staff delegation): `[{category | purpose, sender_hint}]`, at most 32 rules,
  exactly one of `category` (`transactional | billing | reminders | promotional`) or
  `purpose` (a catalog purpose) per rule, one rule per category or purpose,
  `sender_hint` 1-128 printable characters. Invalid → `422 delivery_settings_invalid`.
* **Opaque**: `sender_hint` is an apps/channels inbox / connection reference; the engine
  stores and forwards it and never interprets it.
* **Resolution** (`DeliverySettings.sender_for(purpose)`): a purpose rule wins over its
  category rule; none → `null` (apps/channels keeps its own rule: the last number that
  spoke with the person, else the oldest of the business).
* **Steps**: an occurrence may carry an explicit `OccurrenceRequest.sender_hint` (the
  caller wins); otherwise the rule is resolved when the step writes its task, and the
  value is copied onto `notification_steps.sender_hint` and
  `communication_tasks.sender_hint` (not part of the task's dedupe identity).
* **Every dispatch** (steps and every other task: confirmations, queue, closures):
  `ProviderSendRequest.sender_hint` = the task's `sender_hint`, else the rule resolved at
  dispatch time.
* **Webhook hand-off payload** (`WebhookDeliveryProvider`): new **top-level** key
  `"sender_hint": "<string>" | null` next to `channel`, `recipient`, `content`,
  `organization_id`… (not inside `content`).
* "Try another number of the same business before dropping a channel" (design §2.6) is
  apps/channels' job with this hint; the engine does not model numbers.

## N6 — recurring charge plans, and `ReminderPlan`

Recurring plans live in Receivables (`docs/architecture/receivables.md`, "Recurring
charge plans"): each period is an ordinary receivable and gets its payment-reminder
occurrence through this scheduler (program `receivables.payment_reminders`), so the
recurring case needs no new program type. Migration `0044_receivable_plans`.

**`ReminderPlan` is deprecated** (API unchanged, nothing removed): `reminder_plans`
(`daily_times`, no texts, no product flow uses it) is not absorbed into the scheduler in
this phase. Path: (1) new work uses programs (domain-owned anchors) or receivable plans
(billing); (2) when a non-billing recurring reminder is needed (daily medication), it is
added as a recurring anchor generator that opens one occurrence per period through
`NotificationScheduler.open_occurrence`, like plans do through receivables; (3) a contract
migration then retires `reminder_plans` and its `communications/reminder.materialize`
action once no active plan remains. Its capabilities (`reminders.*`) stay outside the
owner's authority (subject-only), as before.
