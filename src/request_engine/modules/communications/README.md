# Communications module

> **V3 baseline module.**

Owns the durable business intent and outcome of **transactional communications**. It does not own provider transport infrastructure and it is not a marketing automation platform.

Core concepts:

```text
CommunicationTask
CommunicationDelivery
CommunicationTemplate / TemplateRef
CommunicationPreference
ContactEndpoint reference/contract
ReminderPlan
ReminderAcknowledgement when required
```

Typical purposes:

```text
appointment_confirmation
appointment_reminder
attendance_confirmation_request
reservation_changed
reservation_cancelled
queue_turn_approaching
slot_offer_available
request_completed
medication_reminder
```

The originating business transaction commits before provider I/O occurs. Communications are derived/created after authoritative facts are durable, then scheduled/claimed and delivered through adapters such as n8n, WhatsApp, SMS, email or voice providers.

`ScheduledAction` lease/retry/fencing mechanics belong to `platform/scheduling`; this module owns why a communication/reminder exists, its policy, delivery semantics and business acknowledgement.

## Staff invitation email

Tenancy records closed-purpose staff invitation delivery through
`contracts/staff_invitations.py` in its own authoritative transaction. An
unregistered email recipient is not fabricated as a Party or a verified contact.
`staff_invitation_deliveries` stores only destination, bounded expiry and an
opaque governed-secret reference/digest. Its dispatch action contains only the
delivery identifier; raw acceptance proofs never enter PostgreSQL or audit.

`StaffInvitationDeliveryScheduledHandler` commits `attempting` under the
ScheduledAction fence and delivery-row lock, releases the transaction, then
publishes through `RecoverySecretDelivery`. It renews and revalidates the fence
before finalization. Reclaimed `attempting` or `unknown` work reconciles the
same deterministic provider key and never blindly sends again. Definitive
pre-transmission failures permit bounded retries; exhaustion becomes `failed`.
Unresolvable SMTP uncertainty remains explicitly `unknown`, not delivered.

Resend, revoke and acceptance cancel unfinished generations through the same
contract/transaction. Cancellation and prepare serialize on the delivery row;
finalization cannot replace `cancelled`. A send already prepared before
cancellation may finish transport, but Tenancy invalidates its old proof. No
claim of retracting in-flight email or exactly-once SMTP delivery is made.

## Baseline execution semantics

- `CommunicationTask` is durable intent. Creating a new task and its first `dispatch_task` ScheduledAction is one tenant-scoped transaction.
- Idempotency-key replay and domain `dedupe_key` are distinct. Reusing a dedupe key is legal only when it identifies the exact same communication intent; differing payload/recipient/template is a conflict.
- Provider/network I/O never occurs while the authoritative task transaction is open.
- A concrete endpoint is resolved and the `CommunicationDelivery(status=attempting)` fact is committed before provider I/O begins.
- Each delivery attempt receives a deterministic provider idempotency key derived from `CommunicationTask + attempt_no`.
- The worker executes three phases: `prepare DB transaction -> provider I/O -> finalize DB transaction`.
- A crashed/leased replay that finds the latest Delivery in `attempting`, `accepted` or `ambiguous` performs provider lookup/reconciliation before any new send.
- Transport outcome reports return through the signed provider-event HTTP callback (`docs/v3/10-worker-runtime-hardening.md`, "Authenticated HTTP callback surface"); the webhook handoff carries `organization_id` only so the gateway can select its callback key.
- A send-side exception is treated conservatively as `ambiguous`; it is never interpreted as proof that the provider did not accept the request.
- `accepted` and `ambiguous` results schedule a fenced `reconcile_delivery` action. Repeated `accepted` lookups may schedule another future reconciliation, but replay first reuses already-scheduled future work.
- `delivered` is terminal and completes the CommunicationTask. Late nonterminal, failed or not-found results cannot downgrade the same Delivery or emit a contradictory task failure.
- A non-retryable provider failure is also terminal for that Delivery and fails the CommunicationTask. A late `delivered` result for that same already-terminal failed attempt is ignored so one task cannot emit both terminal failure and completion facts.
- A retryable provider failure is provisional: it returns the task to `pending` and schedules a **new** future `dispatch_task` keyed by the Delivery that failed. If later reconciliation proves that same failed attempt was actually delivered, it may recover to `delivered` because no terminal task-failure fact was emitted; the already-scheduled retry then observes the completed task and becomes a no-op.
- An old/reclaimed lease that observes a future retry cannot bypass its backoff.
- Lookup infrastructure failures retry the lookup action; they do not trigger a send.
- Exactly-once external delivery is not promised. The contract is duplicate-resistant, provider-correlated and reconciliation-first after uncertainty.

The initial `channel_policy` surface is intentionally small:

```json
{
  "channels": ["whatsapp", "sms"],
  "provider_key": "provider-name",
  "retry_after_seconds": 60,
  "reconcile_after_seconds": 300,
  "max_escalations_per_task": 2,
  "max_contacts_per_subject_per_day": 5
}
```

`channels` is ordered. `sms` and `voice` resolve against a `phone` ContactPoint; `email` and `whatsapp` resolve against matching endpoint types. An explicit ContactPoint must still match the policy and remain active. Automatic endpoint selection only uses active, verified ContactPoints.

## Notification purpose catalog (N0, 0038)

Design `request-engine-app/docs/planes/notificaciones-genericas.md` §2.1. Every purpose
the engine creates is described once in `domain/purpose_catalog.py`: key, category
(`transactional` | `billing` | `reminders` | `promotional`), priority (lower = more
urgent; informational until N2), default channel ladder, allowed channels, `replyable` +
`reply_kind` (`reservation` | `payment` | `consent`: how apps/channels links a reply
today), quiet-hours behavior (`shift`, `always_shift`, `expire`: dropped inside the window,
used by `queue_turn_no_show`, `appointment_no_show` and `slot_offer_available`) and
the JSON Schema of the task `render_context`. Derived from it: the organization
channel-policy vocabulary (`ORGANIZATION_CHANNEL_PURPOSES`, `ChannelPolicyPurpose` kept as
typed keys and checked at import), quiet hours (`PATIENT_PURPOSES`,
`ALWAYS_SHIFT_PURPOSES`) and the payment purposes. Projections, all checked by tests:

- table `request_engine.notification_purposes` (migration `0038_notification_purposes`,
  global read-only reference data, app login SELECT only; `organization_channel_policies.
  purpose` references it instead of a CHECK list; `tests/db/test_notification_purpose_catalog.py`);
- the committed contract `docs/contracts/notification-purposes.json` for apps/channels,
  generated by `uv run python scripts/dev/export_notification_purposes.py` (`--check` in
  `tests/modules/communications/test_purpose_catalog.py`);
- `GET /v1/communications/purposes` (`communications_purposes_list`, capability
  `communications.read_configuration`, no Party authority, `Cache-Control: no-store`):
  `{schema_version, purposes: [...]}` with the same items as the JSON contract.

Free-form purposes of explicit tasks / ReminderPlans (e.g. `medication_reminder`) remain
outside the catalog: no organization policy and no quiet hours, as before. Adding a
purpose = one catalog entry + one migration row (+ regenerate the JSON).

## Organization channel policies (docs/v3/44 §6.5)

Operators can configure one organization-level channel policy per supported
purpose (`PUT /v1/communications/channel-policies/{purpose}`, capability
`communications.configure` + `operations.manage_profile` authority, optimistic
revision). The purpose vocabulary is the notification purpose catalog (below; every
catalog purpose, enforced in PostgreSQL by a foreign key since 0038 — before N0 the HTTP
path only accepted the first ten purposes). Resolution precedence for a task:

```text
task-level channel_policy > enabled organization policy > hardcoded default
```

A task defers to the organization policy only when its frozen
`channel_policy` is exactly the patient-transactional default sentinel (the
shape frozen by slot-offer and operational-recovery intents). A missing row is
"not configured" (default applies); a row with `enabled = false` rejects the
creation of NEW intents for that purpose while in-flight tasks — which froze their
own snapshot — keep delivering. Explicit commands (`communications.create_task`, the
third-party consent envelope) reject with the typed `ChannelPurposeDisabled` error
(`channel_purpose_disabled`). Worker paths never fail on it
(`INV-CHANNEL-PURPOSE-DISABLED-001`): the Reservation lifecycle reconcile simply creates
no task for a disabled appointment purpose (a task created before the switch is kept
unless the Reservation change made it stale) and completes the Outbox fact; a
ReminderPlan occurrence is skipped with `purpose_disabled` and the plan's next
occurrence stays scheduled; with `slot_offer_available` disabled the release / offer
chain issues no SlotOffer, hold or notice (`SlotOfferNotificationPort.
slot_offer_notifications_enabled`) and leaves the SlotOpportunity open — re-enabling
does not retroactively offer it. When enabled, the `slot_offer_available` task is created
with its `dispatch_task` (dedupe `communications:dispatch:{task}:v1`, due at once) in the
offer's transaction, like every other notice intent (round-3 audit 2026-12-01: before,
the offer held the time and the patient was never told). `count_disabled_purposes` (via
`contracts/onboarding.py`) backs the `channel_purpose_disabled` readiness
blocker of `GET /v1/onboarding/readiness`.

### Configure authorization and replay (2026-10-06)

Pre-production disposition: strengthen admission without changing the HTTP path,
operation ID, capability, typed command, receipt namespace or revision semantics.
Configure requires current `communications.configure`, active authority Party and
exact `operations.manage_profile` Representation inside its transaction BEFORE
idempotency lookup. A completed receipt does not restore withdrawn authority.
An admitted Command may finish before a later withdrawal; later replay is denied.
Principal SHARE -> Party SHARE -> committed Representation read avoids the
Representation trigger's lock inversion. No grant row lock follows Principal.
See `docs/architecture/administrative-transaction-authority.md` for guarantees,
restricted-role evidence and deliberate limits; this is not universal session,
delegation or agent-policy linearization. Existing frozen delivery intents are
unchanged. No new DB privileges, automatic grants or provider I/O are added.

## Delivery escalation (F7b, docs/v3/36 section 4)

A terminally failed channel attempt no longer ends the notification: the
escalation step (`adapters/db/escalation_commands.py`) walks the policy
channel ladder sequentially. Triggers are a closed vocabulary —
`definitive_failure` (non-retryable provider result), `delivery_deadline_missed`
(expiry gates), `recipient_unreachable` (pinned channel lost its contact
point) — wired in `escalation_triggers.py` at the delivery-store failure
sites; they commit atomically with the task-failure marking.

- One escalation decision = one ledger row
  (`communication_escalations`, append-only) plus one child task whose
  deterministic dedupe key is `communication:escalation:{parent}:{to_channel}:{ordinal}:v1`.
  The parent row lock serializes decisions; a live lineage task or an existing
  ledger row makes a repeated trigger a no-op; at most one live task per
  lineage is backstopped by the `communication_tasks_live_lineage_uq` index.
- The next channel is the first policy channel after the last attempted one
  with an active+verified contact point; channels without one count as
  exhausted. The child is pinned to that channel's contact point and enters
  the ordinary dispatch machinery. A child created after the parent deadline
  still receives one workable delivery window (`max(parent.expires_at, now +
  max(retry, reconcile) seconds)`).
- Guards: `max_escalations_per_task` (default 2) bounds ladder length; the
  fatigue guard counts communication tasks created today for the recipient
  party across all lineages (`max_contacts_per_subject_per_day`, default 5).
- Terminal lineage facts are never silent: no remaining channel closes with
  `communication.lineage_unreachable.v1` (reason `unreachable`), ordinal
  exhaustion with reason `escalation_exhausted`, guard refusal with reason
  `fatigue_limited`. A recipient that no policy channel can reach at all
  still ends in the durable `delivery_configuration_invalid` poison, since
  there is no channel to escalate to.

## Reservation-relative communications

Appointment communications are derived from a committed Booking lifecycle snapshot. They are not `ReminderPlan` recurrences.

The initial reservation purposes are:

```text
appointment_confirmation
appointment_reminder
attendance_confirmation_request
```

Their semantic dedupe keys include the Reservation and its scheduled start. A reschedule therefore creates a new generation while pending work from the old start becomes cancelled. Replaying the same Reservation lifecycle event reconciles a desired set and reuses the existing generation instead of cancelling and recreating it.

A cancellation cancels pending Reservation communication intents and their pending dispatch actions. A delivery already in provider reconciliation remains governed by normal delivery reconciliation; Communications does not claim exactly-once external delivery.

Booking owns Reservation and attendance state. Communications may translate an authenticated provider response into Booking's public attendance command contract, but it must never update Booking tables directly.

## ReminderPlan baseline

The initial recurrence type is deliberately narrow:

```json
{
  "type": "daily_times",
  "times": ["08:00:00", "20:00:00"],
  "max_lateness_minutes": 60
}
```

- Times are local wall-clock values interpreted in the plan's explicit IANA timezone.
- A nonexistent DST wall-clock time is skipped for that date.
- An ambiguous DST fold emits exactly once at the first chronological UTC instant.
- `max_lateness_minutes` prevents catch-up storms: if an occurrence is too old when a worker handles it, no CommunicationTask is created for that occurrence and the recurrence advances to the next future occurrence.
- Materializing one occurrence and scheduling the next occurrence happen in the same tenant transaction.
- Concurrent/replayed materialization of the same occurrence serializes under the ReminderPlan root and converges to one CommunicationTask, one dispatch intent and one next occurrence.
- The scheduler lease is completed only after that transaction commits. If the worker crashes before lease completion, deterministic dedupe keys make replay safe.
- Reprocessing an older leased occurrence first checks whether a later occurrence was already scheduled, so a delayed replay does not fork the recurrence chain.
- Cancelling a ReminderPlan cancels its pending future reminder ScheduledActions. A concurrently leased occurrence rechecks plan status under the ReminderPlan lock and becomes a no-op if the plan is no longer active.

Medication reminders execute an already-authorized ReminderPlan. This module does not infer dosage, alter treatment, or make clinical decisions.

## Concurrent initial channel configuration

Setting an absent organization/purpose policy requires `expected_revision=0`.
Concurrent initial commands with different idempotency keys resolve through the
unique organization/purpose constraint: one creates revision 1, and the loser
raises the existing revision conflict (HTTP 409), not a technical 500. The loser
does not overwrite the winner or retain an idempotency receipt/audit record.
Current capability and Representation checks still precede creation and replay.
Refresh configuration before proposing a new revision-sensitive intent; do not
blindly retry with a replacement key. This does not alter delivery semantics.


## Owner dashboard summary (`communications_summary_read`)

`GET /v1/communications/summary` (capability `communications.read_summary`) counts the
tenant's CommunicationTasks scheduled in a window of at most 92 days by purpose, task
status and latest delivery status (`adapters/db/communication_summary_reader.py`). It is
read-only and never returns contents or recipients.

## Third-party consent intent (`third_party_consent`)

The Requests consent envelope (`third_party_consent_request`) creates, in its own
transaction, one CommunicationTask for the holder through
`PostgresThirdPartyConsentNotificationIntent`: purpose and template
`third_party_consent` (`template_key = third_party_consent.request`, version 1),
pinned to the holder's possession-verified WhatsApp contact point, task-level
policy `{"channels": ["whatsapp"]}` (so an organization policy never widens it),
`expires_at` equal to the envelope expiry and dedupe key
`third-party-consent:{id}:request:v1`. The render context carries the envelope
id, action, the requester's declared name, the current and proposed start and the
expiry; the webhook transport maps the template key to the approved WhatsApp
template. There is no engine email transport for CommunicationTasks (every
channel goes through the webhook provider), so email consent is not offered.
An organization may disable the purpose with its channel policy; creation then
fails with `channel_purpose_disabled` and nothing is recorded.


## Patient notices: business changes, closed days, follow-up recall (0015)

Owner plan `atencion-autonoma` phases 2 and 3. Contracts:
`booking/contracts/patient_notices.py` (facts) and
`communications/contracts/patient_notices.py` (port); adapter
`adapters/db/patient_notice_intent.py`; worker composition
`entrypoints/worker/reservation_lifecycle.py` and
`entrypoints/worker/patient_notice_events.py`.

| purpose | `template_key` | when |
|---|---|---|
| `reservation_changed` | `reservation_changed.rescheduled` | `reservation.rescheduled.v1` with `initiated_by = business` |
| `reservation_changed` | `reservation_changed.day_closed` | `catalog.location_closed.v1` / `booking.resource_unavailable.v1`, one per confirmed future Reservation the closed range covers |
| `reservation_cancelled` | `reservation_cancelled` | `reservation.cancelled.v1` with `initiated_by = business` |
| `follow_up_due` | `follow_up_due` | `reservation.checked_in.v1` / `service_session.completed.v1` when the service has `follow_up_after_days` |
| `appointment_no_show` | `appointment_no_show` | `reservation.no_show_recorded.v1`, only when Booking says the no-show is today, outside a closure in force, the appointment has no queue turn that was not cancelled (the turn tells it: one message per visit) and the patient holds no later confirmed appointment; one per appointment (`reservation:{id}:no-show:v1`), WhatsApp unless an organization row orders channels, expires at the end of the appointment's local day, never sent inside quiet hours (owner decision 2026-11-30; audit 2026-12-01) |

The queue counterpart `queue_turn_no_show` (`queue.entry_no_show.v1`, reply kind
`queue_turn`) goes through the turn-notice intent like the other queue notices: once per
turn, outside the per-turn cap, WhatsApp only, never on a closed day, never when the
patient already has another active turn today or later or a confirmed appointment later
(the appointment notice checks the same two things). A patient notice of an organization
with no timezone at all is read in the platform default `America/Santo_Domingo`.

«One per visit» is the rule: two different visits marked «no vino» the same day (two
turns, or a turn and an unrelated appointment) are two messages, unless the second
visit's own rule (another planned visit) stops it.

Both «no vino» offers are re-checked right before the first send (`NoShowNoticeGuard`,
Booking `PostgresNoShowNoticeGuard` and Queue `PostgresTurnNoShowGuard`, wired by
`bootstrap/worker.py`): a visit no longer a no-show today (cancelled, moved, checked in),
now covered by a closure, or followed by another planned visit is cancelled with skip
reason `no_show_superseded`. Both are quiet-hours `expire`: a «no vino» marked after
21:00 is never sent (audit 2026-12-01).

**When an appointment gets its «no vino».** Only the automatic evaluation records an
appointment no-show today: `evaluate_no_show` runs at start + `no_show_after_minutes`,
so `appointment_no_show` fires only for services with an automatic no-show time
configured. The default «Equilibrado» policy leaves it unset, and staff have no command
to mark an appointment «no vino» yet: a button «no vino» for appointments is **pending
the owner's decision** (audit 2026-12-01). Turns of the queue have it (`queue_mark_no_show`).

**Who is the patient.** Booking records `initiated_by` in the lifecycle Outbox fact,
in the same transaction as the change, from the authority that admitted the command
(`SubjectAuthorityEvidence.initiated_by`): only the operator override
(`appointments.subject_override` without an attested patient contact: staff, owner,
the assistant relaying a staff instruction) is `business`. `holder_contact`,
`party_representation`, `booked_by` and a Principal's own Party Representation are
`customer`; an attendance decline is `customer`; recovery reschedules are
`operational_recovery` (they notify through `operational_recovery_rescheduled`).
Facts without the field (recorded earlier) notify nobody.

**Closed days never cancel.** Catalog (Location hours exception `unavailable`,
declared holidays) and Booking (Resource schedule exception `unavailable`) append a
PII-free fact (ids, range and the optional `patient_reason` code; never the free-text
reason). The worker asks Booking for
the confirmed future Reservations the range covers and creates ONE notice per subject
(a patient with three appointments that day gets one message): the subject's earliest
covered Reservation is the anchor (`source_id` and the reservation fields of
render_context) and `affected_count` / `affected_reservation_ids` (ordered by start)
list them all. The Reservations stay confirmed so the assistant can offer new times.
Known limit: a later reschedule/cancellation of the anchor supersedes the pending
grouped notice even if other covered Reservations remain.

**Follow-up recall.** Per service: `communications.follow_up_after_days` of the
OfferingVersion booking policy (`PUT /v1/catalog/offerings/{offering_version_id}/booking-policy`,
`catalog.manage` + `operations.manage_terms`; an AGENT can hold that Representation
through `agent_manage_representations`). The CURRENT effective policy is read when
the visit is attended (not the Reservation's frozen snapshot), so an owner's new rule
applies to the next attended visit. Dispatch at `attended_at + N days`
(`attended_at` = check-in, else served completion). Skipped when the subject already
holds a later confirmed Reservation of the same Offering; a newly confirmed
Reservation of that Offering (any initiator) cancels a pending recall, but only after
the same Booking guard used at dispatch (`FollowUpRecallGuard`) confirms that the
recall's visit now has a later Reservation, so a retried/replayed lifecycle fact of an
earlier or no-show Reservation never withdraws a recall that is still due. "Later
Reservation" always means confirmed, of the same subject and Offering, starting after
the visit and NOT recorded as a no-show (one SQL definition shared by the read and the
dispatch guard).

*Restore.* When that later Reservation is cancelled (`reservation.cancelled.v1`, any
initiator) or recorded as a no-show (`reservation.no_show_recorded.v1`), the worker
looks up the subject's latest attended Reservation of the Offering that starts before
it and, if its current rule still applies and no other later Reservation exists,
re-creates the recall: same `due_at` (`attended_at + N`, current rule), dispatched at
`due_at`, or immediately when that has passed. Dedupe choice: the withdrawn task stays
`cancelled` (terminal, audit trail is never rewritten); the restored recall is a new
task with key `reservation:{visit}:follow-up:restored:{released_reservation_id}:v1`.
The released Reservation is the generation discriminator, so each superseding booking
restores at most once, Outbox replay is a no-op, and the original key's uniqueness is
untouched. No recall (original or restored) is created while any non-cancelled recall
of the visit exists; a per-visit transaction advisory lock serializes concurrent
restores. render_context gains `restored` (`true` on restored tasks, `false` on the
original).

*Stale-recall guard.* The follow-up read and the task commit are separate transactions,
so a booking committed in between could leave a recall that withdrawal never saw. The
first dispatch of a `follow_up_due` task re-checks Booking inside the dispatch
transaction (`communications.contracts.patient_notices.FollowUpRecallGuard`, implemented by Booking
and wired by
`bootstrap/worker.py`) and, when a later Reservation exists, cancels the task and its
pending dispatch actions instead of sending (skip reason `follow_up_superseded`).

*Malformed policy.* A booking policy that does not parse makes the reader raise the
contract error `NoticeFactsInvalid("booking_policy_invalid")`; the worker logs
`follow_up_recall_skipped` (organization, reservation and Outbox event ids, code; no
PII) and completes the attendance / lifecycle fact, which is still published. A covered
Reservation whose frozen policy does not parse is skipped from a closure notice
(`closure_notice_skipped`) without failing the closure fact.

**Channel policy.** Organization row for the purpose wins (`enabled = false` creates
nothing; `enabled = true` freezes the patient-transactional sentinel so dispatch uses
the organization's ordered channels), else the service's booking `channel_policy`,
else `whatsapp, sms, email`. Escalation and the daily fatigue guard of the delivery
ladder apply unchanged (the guard counts these tasks; it does not block creation).

**Supersession.** A later reschedule or cancellation cancels a still-pending
`reservation_changed`; `reservation_cancelled` and `follow_up_due` are not cancelled by
the same Reservation's lifecycle. The lifecycle reconcile runs against the CURRENT
Reservation, whatever fact triggered it, so the rule is state-based: a pending
`reservation_changed` (rescheduled or day_closed) is cancelled only when the
Reservation is no longer confirmed or no longer at the slot the notice describes
(render_context `start_at`, `end_at`, `location_id`). A retry or replay of an older
`reservation.created.v1` / `reservation.rescheduled.v1` therefore keeps a closed-day or
reschedule notice that is still the latest truth; it only replaces what a real change
replaced (reminders and confirmations for an old start time, a notice for an old slot). Dedupe keys:
`reservation:{id}:changed:rescheduled:{revision}:v1`,
`party:{subject_party_id}:changed:day-closed:{closure_id}:v1` (per subject and closure),
`reservation:{id}:cancelled:v1`, `reservation:{id}:follow-up:v1`,
`reservation:{id}:follow-up:restored:{released_reservation_id}:v1`; replay is a no-op.

Lifecycle tasks (`appointment_confirmation`, `appointment_reminder`,
`attendance_confirmation_request`) carry `reservation_id`, `start_at`, `end_at`,
`location_id`, `timezone` (0016), the booking origin (2026-11-11, below), the notice
words (2026-11-12, below) and, for reminders, `minutes_before`.

**Notice words (for channels, 2026-11-12).** So channels can write like a good clinic
receptionist («Su cita de Consulta general con la Dra. Pérez en Centro Médico X, Calle
El Conde #5…»), every lifecycle task also carries, `null` when unknown:

- `service_name`: the Offering's display name;
- `resource_name`: the display name of the Resource the Reservation holds, only when it
  actively holds exactly ONE Resource and that Resource is `exclusive` (one patient at a
  time: the professional); two or more Resources (doctor + room) or a shared (`units`)
  Resource give `null` rather than a guess. The engine has no person/room kind for
  Resources, so a service that books only an exclusive room names the room;
- `location_name`: the Reservation's Location display name;
- `location_address`: the Location address as one human line, `address_line1,
  address_line2, locality, administrative_area` joined with `", "`, blank parts left out
  (postal code and country code are not included); `null` when none is set;
- `patient_name`: the display name of the subject Party (who the appointment is for —
  possibly a child or relative of the contact who booked), never the booker.

Never internal notes, Request text or health data. The words are read when the intents
are computed and frozen in the task snapshot: a later rename of the service, Location,
Resource or patient does not change an already written task (a reconcile with the new
words hits the same dedupe key and is treated as the same intent), so an already
scheduled reminder may use the old words. Dedupe keys stay `…:v1`; tasks written before
these keys existed simply lack them (channels treats missing as `null`). The patient
notices below carry the same `resource_name`, `location_address` and `patient_name`
next to their own `service_name` / `location_name` (`resource_name` counts only active
claims, so it is `null` on `reservation_cancelled`, whose `resource_names` still lists
the Resources last held).

**Booking origin (for channels).** Every lifecycle task carries:

- `booked_via`: `"inbound_contact"` when the booking command carried an admitted
  `X-RE-Inbound-Contact` (the patient or someone for them booked by chat), else
  `"business"` (staff panel, owner or agent tool without the header, waitlist offer
  acceptance, integrations; the Reservation does not record which of these);
- `booked_by_contact`: `{"channel": "whatsapp"|"phone"|"email", "value": "<canonical>"}`
  for `inbound_contact`, else `null`. `value` is the immutable, attested booking contact
  of the Reservation in the canonical form of a ContactPoint `normalized_value`
  (`+E164` for numbers) — the same form as the delivery `destination`.

Use in apps/channels: when `purpose = appointment_confirmation`, `booked_via =
"inbound_contact"`, the delivery channel is `whatsapp` and `destination` equals
`booked_by_contact.value`, the assistant already summarized the booking in that chat, so
channels may settle the delivery without sending a second message. The engine still
creates the task (it does not know the destination until dispatch). Both fields come
from immutable Reservation columns, so a replayed reconcile keeps the same dedupe
identity; a task recorded before these fields existed is kept as is (dedupe conflict
treated as the same intent).

**Default policy of a new service («Equilibrado», 2026-11-11, 3-day reminder and slot
recovery added 2026-11-30).** A bookable service created without a booking policy
(`catalog_manage_offerings` with `reservation_policy` omitted or `null`) gets:
`communications.confirmation = true`, `reminders_before_minutes = [4320]` (one reminder
3 days before: Kaiser RCT, n=54,066, reminders at 3 days and 1 day gave 4.4 % no-shows
against 5.3 % with one), `attendance.confirmation_required = true` with
`attendance_request_before_minutes = 1440`, `decline_action = keep`,
`no_response_action = keep`, `channel_policy.channels = ["whatsapp", "email"]` (retry
60 s, reconcile 300 s) and `slot_recovery = {enabled: true, minimum_lead_minutes: 120}`
(a freed time starting at least 2 hours later is offered to the waitlist, 30 minutes per
candidate, never inside quiet hours; Queue README «Released-slot recovery»). Messages only: SMS is not carried by
apps/channels yet (`channel_not_configured`) and calls stay off. Semantics:

- the confirmation is created when the booking fact is reconciled and dispatched right
  away; reminders and the attendance request are created only if their instant
  (`start_at - offset`) is still in the future when the booking (or reschedule) is
  reconciled. A booking made closer than the lead time gets **no** attendance request
  (it is skipped, never sent late or immediately), and a booking made 1-2 days ahead
  gets no 3-day reminder; the confirmation still goes;
- a reminder and an attendance request at the same lead are two different tasks and
  two messages; the default therefore has no separate day-before reminder: the
  attendance request doubles as it (channels writes day, hour and place);
- an unanswered attendance request changes nothing (`no_response_action` supports only
  `keep`); a «no» is recorded and keeps the appointment (`decline_action = keep`) for
  staff or the agent to act on; `decline_action = cancel` would cancel and release the
  slot on a «no» and is not the default;
- an explicit policy, even with everything off, is stored as sent; a product that is
  never bookable keeps everything off; existing services are not rewritten (the app
  offers «aplicar a todos» through `catalog_manage_offering_version_booking_policy`).

`PATIENT_TRANSACTIONAL_CONTACT_CHANNELS` (`whatsapp, sms, email`) is unchanged: it is
the *sentinel* of tasks with no task-level policy (slot offers, recovery, patient and
queue notices) that makes dispatch defer to the organization's per-purpose policy, and
in-flight tasks are recognised by that exact set. Booking-policy tasks never use the
sentinel (their policy carries retry/reconcile), so the service default above is what
governs appointment messages. The `sms` hop in the sentinel only matters for a patient
whose only verified number is a `phone` ContactPoint (one `channel_not_configured`
attempt, then the next channel); an organization that wants no SMS hop configures the
purpose policy. With the default `["whatsapp", "email"]`, a patient whose only verified
contact is a `phone` ContactPoint is not reached by appointment messages.

render_context (all purposes): `reservation_id`, `location_id`, `location_name`,
`timezone` (IANA: Location, else organization default, else the platform default America/Santo_Domingo), `service_name`,
`offering_id`, `offering_version_id`, `offering_key`, `resource_names`,
`resource_name`, `location_address`, `patient_name` (notice words, above); plus
`revision`, `start_at`, `end_at` for the three reservation notices; `reason`
(`rescheduled_by_business` with `previous_start_at`, `previous_end_at`,
`previous_location_id`; `day_closed` with `closure_kind`, `closure_id`,
`closure_start_at`, `closure_end_at`, `affected_count`, `affected_reservation_ids`;
`cancelled_by_business`); `patient_reason` on the three reservation notices
(`reservation_changed.rescheduled`, `reservation_changed.day_closed`,
`reservation_cancelled`; always present, `null` when the operator gave none); and for
`follow_up_due` `last_visit_at`, `follow_up_after_days`, `due_at`, `restored`.

**Patient reason (closed code, never text).** A business reschedule / cancellation
(`appointments_reschedule`, `appointments_cancel` without `X-RE-Inbound-Contact`, i.e.
`initiated_by = business`) and the closure commands
(`catalog_location_hours_exception_upsert`, `PUT /v1/operations/organization/holidays`
per holiday, `booking_resource_exception_set`; active `unavailable` only) accept an
optional `patient_reason` from the closed vocabulary of
`catalog/contracts/patient_reasons.py`: `doctor_unavailable`, `emergency`, `illness`,
`holiday`, `facility_issue`, `schedule_change`. It is persisted in the PII-free Outbox
fact the notice is built from (and in the command audit row and idempotency receipt);
the worker validates it again and Communications copies it to `render_context.patient_reason`.
The free-text `reason` those commands also accept is internal: it stays in audit /
Booking facts and never enters a render context. A patient-side change carrying a
`patient_reason` is rejected with 422 `patient_reason_not_applicable` before any write.

## Quiet hours for patient notices (0016)

The engine owns *when* a patient is written to. Setting: one row per organization in
`request_engine.organization_quiet_hours`, configured with
`PUT /v1/communications/quiet-hours` (operationId
`communications_configure_quiet_hours`, capability `communications.configure` +
`operations.manage_profile` Party authority, `Idempotency-Key`, optimistic
`expected_revision`; body `authority_party_id`, `enabled`, `local_start`, `local_end`,
optional `timezone`) and read with `GET /v1/communications/quiet-hours?authority_party_id=`
(`communications_quiet_hours_get`, `communications.read_configuration`). Without a row
the default applies: **enabled, 21:00-07:00** (revision 0, `configured=false`).
`enabled=false` switches quiet hours off for the organization. Start and end must
differ; a window may cross midnight.

**Which clock.** The task's `render_context.timezone`: patient notices carry the
Location's IANA zone (else the organization default, else the platform default America/Santo_Domingo) and since 0016 the
Reservation lifecycle tasks (`appointment_confirmation`, `appointment_reminder`,
`attendance_confirmation_request`) carry the same `timezone` key. Tasks without one
(slot offers, operational recovery, third-party consent) use the setting's optional
`timezone`; with neither, quiet hours are not applied (the engine never guesses a
patient's clock). DST: local instants resolve with `fold=0` (a window end inside a
spring-forward gap resolves just after the gap).

**Rule** (`domain/quiet_hours.py`, applied by `prepare_dispatch` right before a send is
prepared — first attempt, delivery retry or escalation child alike — for the
organization channel-policy purposes only):

| purpose | inside the window |
|---|---|
| `follow_up_due`, `reservation_changed`, `reservation_cancelled` | always moved to the window end |
| `queue_turn_no_show`, `appointment_no_show`, `slot_offer_available` (`expire`, migration 0063) | dropped: the task is cancelled with its pending dispatch actions, skip reason `quiet_hours_expired`, never sent, and the Outbox fact `communication.notice_dropped_in_quiet_hours.v1` is written (Queue withdraws a waitlist offer nobody was told about); a same-day rebook offer after 21:00 is useless, and Queue does not issue waitlist offers inside the window at all (Queue README) |
| every other patient purpose (confirmation, reminder, attendance request, recovery, consent) | moved only when the window end is strictly before both `expires_at` and the appointment start (`render_context.start_at`); otherwise sent at the original time |

A move schedules one new `dispatch_task` at the window end plus the task's anti-ban
offset of 0-45 minutes (see below; the window end itself when that instant would not be
strictly before `expires_at` and the appointment start; dedupe key
`communications:dispatch:{task}:quiet-hours:{window_end}:v1`, so a repeated prepare adds
nothing) and the current attempt ends with skip reason `quiet_hours_deferred`; no
delivery row is written. The decision is recorded on the task in
`communication_tasks.quiet_hours_decision`: `deferred_to_window_end`,
`kept_for_deadline` (sent inside the window because waiting would pass the appointment
or expiry) or `expired_in_quiet_hours` (dropped). Reconciliation lookups of an in-flight delivery are never deferred.

## Anti-ban spreading of automated sends (INV-SEND-SPREAD-001)

Organizations link their own WhatsApp number (WAHA); many identical automated messages
from one number in the same second look like spam and risk a ban. Automated patient
notices therefore dispatch at a deterministic per-task offset from their planned
instant (`domain/send_spreading.py`, named constants; these are not limits on model
calls). The offset is SHA-256 of the CommunicationTask id modulo the window (whole
seconds): replays, retries and other workers compute the same instant, so dispatch
dedupe keys stay stable and nothing is scheduled twice.

| send | dispatch instant |
|---|---|
| quiet-hours release (any patient purpose) | window end + 0-45 min |
| `reservation_changed.rescheduled`, `reservation_cancelled` (business), `appointment_no_show` | creation + 0-2 min |
| `reservation_changed.day_closed` (one closure, many patients) | creation + 0-20 min |
| `follow_up_due` | max(due, now) + 0-60 min |
| `appointment_reminder`, `attendance_confirmation_request` | planned - 0-15 min, never before creation, never later than planned |

A later spread instant must stay strictly before `expires_at` and the appointment start;
otherwise the unspread instant is used. The task's `not_before` keeps the exact planned
instant. Not spread: `appointment_confirmation` (sent at booking), ReminderPlan
occurrences (the occurrence action runs at the configured time and creates the task
then; spreading them earlier would need the occurrence fence changed), slot offers,
operational-recovery and third-party-consent notices.



`REQUEST_ENGINE_WEBHOOK_BASE_URL` must be https. For a local stack only,
`REQUEST_ENGINE_WEBHOOK_ALLOW_INSECURE_LOOPBACK=true` additionally admits
`http://localhost`, `http://127.0.0.1` and `http://[::1]` (any port/path, no userinfo);
any other http URL is still refused, any value other than `true`/`false`/empty fails
worker start, and API-managed webhook configuration keeps requiring https. Off by
default; never set it in production.

## Payment reminders (0036, design cobros §5; scheduler since 0039)

Purposes `payment_due_soon`, `payment_due_today`, `payment_overdue` (organization channel
purposes; quiet hours apply). Receivables decides what is due and when
(`docs/architecture/receivables.md`); since 0039 its plan is a notification occurrence of
the one scheduler (next section): task `source_kind = 'ReceivableNotice'`, `source_id` =
step id, dedupe `receivable-notice:{step_id}:v1`, `template_key` = purpose, dispatch
spread 0-10 min; `render_context`: `concept`, `amount`, `currency`, `due_date`,
`payment_url` (nullable), `patient_name`, `receivable_id`, `timezone`. Notices planned
before 0039 drain through `contracts/payment_notices.py` /
`adapters/db/payment_notice_intent.py` (legacy, expand/migrate/contract). Channels writes
the text.

## Notification programs: one scheduler of relative ladders (N1, 0039)

`contracts/notification_programs.py`, `adapters/db/notification_scheduler.py`,
`domain/notification_program.py`; full contract and the migration plan of the other
producers in `docs/architecture/notification-programs.md`. A domain opens an occurrence
(subject, generation, anchor, steps) in its own transaction; each step fires through
ScheduledAction `communications/notification_step.fire` v1, re-checks the owner's
`SubjectDueCheck` (registered per `source_kind` by the worker bootstrap: `Receivable`,
`Reservation`, `ReservationFollowUp`), and writes at most one task that then follows the ordinary dispatch path
(quiet hours, channel policy, escalation). A new generation or a domain stop cancels
planned steps and pending tasks atomically. Optional steps are fatigue-guarded across
programs and capped per person per day (N2). Since 0040 appointment reminders,
attendance requests, the unanswered-attendance call (voice, `unless_replied`) and
follow-up recalls run on it; the reply signal arrives as provider event
`reply_received`. Recipient preferences (N2, `communication_preferences`), the
business's delivery settings (voice switch, daily cap, senders per category/purpose,
N1-N3) and the `sender_hint` forwarded in the webhook hand-off are documented in the
architecture doc.
