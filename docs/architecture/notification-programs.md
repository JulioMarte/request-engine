# Notification purposes and programs (N0, N1)

Status: **N0 implemented; N1 implemented for payment reminders (receivables) only.**
Migrations `0038_notification_purposes`, `0039_notification_programs`. Product design:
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

## Not migrated in this phase (and why)

* **Appointment reminders / attendance requests and follow-up recalls** still use
  `reservation_lifecycle_intent.py` and `patient_notice_intent.py`. They already behave as
  state-based ladders (the Booking snapshot's offsets, recomputed on every lifecycle fact,
  with stale-task cancellation and the follow-up dispatch guard), but they write their
  tasks **when the booking is reconciled** (pending, `not_before` = the instant) while the
  scheduler writes a task **when the step fires**. Moving them changes when tasks exist
  (summary counts, ~10 PostgreSQL suites assert the eager shape) and needs Booking to
  implement `SubjectDueCheck` for `Reservation` (generation = start + subject change).
  Planned path: (1) Booking `SubjectDueCheck` for `Reservation` (confirmed, same start,
  same subject) and for the follow-up visit (the existing `FollowUpRecallGuard` SQL);
  (2) lifecycle reconcile opens an occurrence (program `appointments.reminders`, steps =
  `reminders_before_minutes` → `appointment_reminder` with `offset_minutes = -m`, the
  attendance request → `attendance_confirmation_request`, `expires_after = null`,
  template/early-spread kept), confirmation stays immediate; (3) keep the dedupe keys
  `reservation:{id}:reminder:{m}:{start}…:v1` by letting the occurrence carry a per-step
  dedupe key template (one more column), so tasks already pending keep converging; (4)
  rewrite the eager-shape assertions. Not done here: it is a separate, reviewable change.
* **Closure offers** keep their own pacing (`closure-offers.md`): their steps depend on
  answers and on held capacity (offer → answer window → call list), which is a small
  workflow with branches, not a relative ladder; forcing it into programs would break the
  "no branches" limit.
* **`ReminderPlan`** (`daily_times`, unused by any product flow) stays as is, API
  unchanged. Path: N6's recurring anchor generator opens one occurrence per period
  (subscription, membership, daily medication) through this same contract; then
  `ReminderPlan` is re-expressed as a recurring program and its own occurrence chain is
  retired in a contract step.

## Unanswered attendance → call (design only; the sweeper stays)

Today `apps/channels` (`notices/calls.ts` `sweepUnanswered`) calls a patient who did not
answer the attendance question within the business's `confirmation_call_after_minutes`.
It runs outside the engine's quiet hours and fatigue guard. Moving it into a program step
(`channel = voice`, condition "no reply yet") needs a **reply signal the engine trusts**,
which does not exist: replies live only in channels (`conversations.last_inbound_at`,
`pending_reminder`). Building it safely needs:

1. a signed channels → engine report, e.g. `POST /v1/communications/tasks/{task_id}/reply`
   (new capability for the channels service principal, idempotent by the provider
   message id, carrying `received_at` and the delivery id it answers), recorded as a
   fact on the CommunicationTask (`replied_at`);
2. a step condition `unless_replied_to: <ordinal>` evaluated in the fire transaction
   (reads `replied_at` of the earlier step's task);
3. a `voice` transport in channels for engine tasks (today calls are placed by channels'
   own runner);
4. quiet hours and the fatigue guard then apply as to any step (the call step would be
   `optional`).

Until (1)–(3) exist the sweeper stays in channels. No engine change was made for it.

## Seams left for N2 / N3 / N6

* `PreferenceCheck.refusal(tx, organization_id, recipient_party_id, purpose)` is called
  before every step writes a task; `NotificationStepFire(preference_check=…)` — nothing
  is wired yet.
* `sender_hint` columns on `notification_steps` and `communication_tasks` (nullable,
  ignored by dispatch).
* Recurring anchors: any generator opens occurrences through `open_occurrence` with its
  own `source_kind`, a generation per period and a registered `SubjectDueCheck`.

## What other repos must change

**apps/channels**

* Replace its hand-copied purpose lists (`RESERVATION_PURPOSES`, payment purpose checks,
  voice purposes, quiet/fatigue assumptions) with a generated module built from
  `request-engine/docs/contracts/notification-purposes.json` (or read
  `GET /v1/communications/purposes` with a service principal holding
  `communications.read_configuration`). `reply_kind` tells how to link a reply
  (`reservation` → `render_context.reservation_id`, `payment` → `receivable_id`).
* Payment reminder tasks: no change (same `source_kind`, dedupe shape, template keys and
  render keys). `source_id` is now a notification step id instead of a
  `receivable_notices` id; channels never read it.
* Keep `sweepUnanswered` until the reply signal above exists.

**request-engine-agent**: no change required. It may read the catalog for categories
when N2 adds opt-outs by chat.
