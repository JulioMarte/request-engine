# Booking module

> **V3 baseline module.**

Owns local reservation and reservability truth:

```text
Resource
resource capability assignment
AvailabilitySchedule
ScheduleException
CapacityClaim
CapacityHold
Reservation
AttendanceResponse history
ReservationAttendance execution outcome
ReservationArrivalEstimate history
```

Catalog owns `ResourceCapability` vocabulary and immutable `OfferingVersion` mandatory resource requirements; booking resolves those requirements to concrete Resources.

Initial capacity models are only:

```text
exclusive
units
```

Initial commands/queries:

```text
FindAppointmentSlots
AcquireCapacityHold
BookAppointment
ConfirmCapacityHold
CancelReservation
RescheduleReservation
GetReservationStatus
ConfirmAttendance
RecordArrivalEstimate
DeclineAttendance
CheckInReservation
EvaluateNoShow
ChangeResourceAvailability
ChangeScheduleException
```

### Baseline decisions

- `1 Reservation = 1 OfferingVersion + 1 subject + 1 interval`.
- No `ReservationItem` baseline.
- Concrete `Resource` is the baseline tenant-local capacity serialization/lock root; no separate one-to-one `CapacityAuthority` baseline.
- For an explicitly authorized cross-tenant shared-capacity binding on an `exclusive` Resource, Booking locks the tenant-local Resource first and then the hidden `SharedCapacityIdentity` root. Unbound Resources retain the baseline protocol.
- `CapacityClaim` is the common Hold/Reservation capacity-consumption truth. Shared-capacity claim links are private serialization provenance, never a second capacity ledger.
- No `ResourceAllocation` baseline. Add a future `ResourceAssignment` only if execution assignment becomes independently mutable from capacity consumption.
- No CapacityPool, PlanningRevision, external commitment planning or field-service feasibility baseline.

An OfferingVersion may have multiple mandatory resource requirements. Booking must satisfy them atomically with one concrete Resource per requirement and the required units. No OR/k-of-n/late-binding expression language in baseline.

`CapacityHold` is a temporary commitment. Wall-clock expiry is authoritative even before cleanup persists an `expired` state.

Hold confirmation must promote/associate existing claims with the Reservation without temporary Hold + Reservation double counting.

Reschedule is self-overlap safe: lock the Reservation, then the union of old/new Resources in stable-id order; for bound Resources lock the complete shared-root set in stable-id order only after all local Resources; validate the **final** desired state excluding only this Reservation's claims being replaced; atomically mark old claims replaced and insert new claims. Failure/rollback preserves the original Reservation and claims.

Routine schedule changes do not silently rewrite already-committed Reservations. New booking/hold acquisition revalidates schedule under Resource locks; administrative invalidation of an existing Hold/Reservation must be an explicit semantic command.

## Onboarding supply surface (docs/v3/44)

`POST /v1/booking/resources` (`booking.manage_supply`) creates one Resource
with a required Location, optional capability assignments and optional initial
weekly availability (`weekday 0..6` + local wall-clock window, optional
validity dates). With availability it opens one contextual
`resource_location_assignments` row plus `resource_location_availability`
windows; without it, supply is configured later through the operational
resource-assignment surfaces. Capacity models remain `exclusive|units`; the
command never consumes capacity. Booking also resolves the effective
OfferingVersion booking policy (bootstrap policy or latest append-only ledger
row) when planning slots and freezes it into each new Reservation's
`booking_policy_snapshot`. `read_booking_supply` (via `contracts/onboarding.py`)
backs the `no_resource_supply` readiness fact.

## Administrative configuration transport

Resource bootstrap, assignment/retirement, local availability, contextual terms
and schedule-exception commands expose distinct typed HTTP receipt Views. These
Views project application results; application state dataclasses are not public
HTTP schemas. Bodies reject unknown fields, invalid revisions, timezone-less
absolute instants, inverted intervals and invalid local weekly windows before
invoking authoritative handlers. No database or authorization bypass is added.

Pre-production transport disposition (2026-10-03): **ADAPT** previously untyped
context-terms responses to a documented `BookingContextTermsView`. Monetary
`amount` is an exact decimal JSON string (for example `"19.90"`) plus `currency`,
not an imprecise float; consumers must parse it using decimal arithmetic.
Command inputs accept at most 14 integer digits and six fractional digits,
matching the authoritative `numeric(20,6)` storage. Values outside that range
return validation errors instead of being silently rounded or overflowing.
Revision/idempotency/party authority and durable command meanings are unchanged.

Lossless input transport ADAPT (2026-10-06): contextual configure/supersede
amounts accept decimal JSON strings or JSON integers (and native Decimal for
typed Python callers). Fractional JSON numbers, including `1.0`, and booleans
are rejected with 422; their binary-float parsing would otherwise silently
change some valid prices. OpenAPI advertises `string|integer|null`; `null` retains
the existing optional override semantics. Clients must quote fractional prices,
for example `"19.90"`. Owner Commands and direct adapters additionally reject
nonfinite, negative, overflow and inexact values before receipts/writes;
insignificant trailing zeroes remain valid. Exponents outside PostgreSQL numeric's
-16383..131071 representation range, including zero, are rejected explicitly.
`BookingTermsInvalidInput` maps to 422 `invalid_booking_terms_input` for owner
validation, while transport validation retains `validation_failed`. No price is
silently rounded and no authority/idempotency policy or migration is changed.

## Reservation lifecycle and attendance

Reservation commitment and attendance execution are deliberately orthogonal:

```text
Reservation.status
confirmed | cancelled

ReservationAttendance.status
pending | checked_in | no_show
```

`AttendanceResponse` is append-only response history (`accepted|declined`). The newest response is the current response projection. A response changes Reservation concurrency state by advancing `Reservation.revision`.

`ReservationAttendance` records what happened operationally. Check-in and no-show serialize on the Reservation before mutating the one-per-Reservation execution projection.

A no-show is **not** a cancellation. It does not release capacity retroactively and it never creates a `SlotOpportunity`; the reserved interval has already occurred. A decline may cancel a future Reservation only when the immutable `booking_policy_snapshot` explicitly selects `decline_action=cancel`.

Lifecycle automation reads only the Reservation's policy snapshot. It does not reinterpret the current mutable Offering policy after booking.

An appointment is recorded as a no-show only by this automatic evaluation, so only
services with `no_show_after_minutes` configured ever produce
`reservation.no_show_recorded.v1` (and the patient's same-day rebook offer
`appointment_no_show`). The default «Equilibrado» policy leaves it unset and there is no
staff command to mark an appointment «no vino»: that button is pending the owner's
decision (audit 2026-12-01).

The lifecycle reconcile schedules one `evaluate_no_show` ScheduledAction per (Reservation,
start) generation, dedupe key `booking:no-show:{reservation}:{start}:v1`, due at start +
`no_show_after_minutes`. When that moment has already passed at the first scheduling, the
action is due at the database clock instant of that scheduling. A retried or replayed
`reservation.created.v1` / `reservation.rescheduled.v1` never clamps again: once the key has a
row (pending, leased, completed, dead or cancelled) its recorded instant stands, so the fact
completes and the action is neither moved, duplicated nor revived (INV-WORKER-001,
INV-OUTBOX-001; `tests/e2e/test_patient_notice_hardening.py`).

Cancellation and reschedule (including operational-recovery reschedule) refuse a
Reservation whose visit was already served (a `completed` QueueEntry of the
Reservation) with `409 reservation_already_served` (INV-SERVED-VISIT-001): the
commitment was consumed, so releasing or moving its capacity would be false.
The guard runs after the Reservation `FOR UPDATE` lock and locks the
Reservation's serving/completed QueueEntries `FOR SHARE` before any Resource lock;
service completion locks queue -> entry -> resource and never a Reservation, so a
cancel racing an in-flight completion waits for it and then refuses. Booking reads
that Queue fact in SQL inside its own transaction because the module dependency
direction is queue -> booking. Known limit: Queue/Delivery lifecycle commands do
not re-check the Reservation, so a Reservation cancelled while its entry is still
waiting/called/serving can still be served afterwards.

Cancellation and reschedule may expose future capacity for recovery. That recovery begins only after the Booking transaction commits and then enters Queue through its public contract and the Phase 2B `SlotOpportunity -> SlotOffer` state machine.

Provider/network I/O never occurs while booking locks are held. Confirmation/reminder communications and waitlist recovery begin after booking commit through outbox/contracts — but only where the reservation lifecycle outbox handler is actually composed (the reference worker factory passes `reservation_lifecycle_factory`; a `build_worker_process` composition that omits it persists lifecycle events without processing them).

The authoritative transaction/race contract is `docs/v3/02-pre-sql-contract.md`. The cross-tenant extension design and privacy rationale are documented in `docs/v3/12-cross-tenant-shared-capacity-design.md` and ADR 0011.

## Operator reservation reads (day board and calendar)

Both reads are Queries gated by `appointments.day_board` (operator exposure, no per-subject
authority) and are not tool-projected:

- `appointments_day_board` — `GET /v1/appointments/day-board`, at most 36 hours, the same-day
  front-desk projection (`request_read.reservation_day_v1`: attendance, queue, recall and
  served-visit columns).
- `appointments_calendar` — `GET /v1/appointments/calendar`, at most 42 days with
  timezone-qualified bounds, optional `location_id`/`resource_id`, keyset pages ordered by
  `(start_at, reservation_id)` with an opaque cursor bound to the filters
   (`request_read.reservation_calendar_v1`, historical migration `0047`, now in the
   checksummed `0001` baseline). Each row carries the offering
  name and `resources`: the Reservation's current CapacityClaim set (claims not `replaced`),
  with `claim_active=false` once released by cancellation, decline or no-show. That claim set
  is the authoritative Reservation↔Resource link; a Resource assigned to the location is not.

## Visit kind: an appointment for a visitador médico (0057, 2026-11-20)

`reservations.visit_kind` is `patient` (default) or `medical_visitor`. `appointments_book`
takes `visit_kind` (only when not `patient` does it enter the idempotency fingerprint); with
an attested `X-RE-Inbound-Contact` a `medical_visitor` booking is refused with 422
`visit_kind_not_allowed` before anything is read or written (only staff marks a visitor). The
book answer, `appointments_read`, the day board and the calendar carry `visit_kind`. Queue
reads it at admission: a checked-in (or «ya llegué») appointment of a visitor gets a `visitor`
priority fact in the same transaction, unless the desk sent its own priority, so the doctor's
`visitor_slot` orders it and the desk can move it.

Correcting the kind of an existing appointment (booked as a patient by mistake, or the
other way round): `appointments_change_visit_kind` (`POST
/v1/appointments/{reservation_id}/visit-kind`, body `{visit_kind, expected_revision,
reason?}`, Idempotency-Key). It reuses `appointments.change_subject` (same nature: staff
correcting who the appointment is for) and the same rule: HUMAN staff, or the agent under a
staff delegation; the agent on its own authority gets 403 `human_staff_required`. Under the
Reservation lock it changes only `visit_kind` and bumps the revision (time, claims, patient,
commitment and booked-by stay), writes an audit record with old and new kind and the staff's
internal reason, and emits `reservation.visit_kind_changed.v1` (old and new kind, no
personal text; no worker consumes it today). Only before arrival: queue admission decides
the `visitor` priority once, so a checked-in appointment or one with a live queue entry
answers 409 `reservation_not_changeable` and the desk moves the turn instead
(`queue_entry_set_priority`). Other refusals: 409 `reservation_not_changeable`
(`details.reason`: `same_kind`, `not_confirmed`, `started`, `already_served`, `checked_in`,
`in_queue`), 409 `revision_conflict`, 404 `reservation_not_found`.

## Appointment notes (staff documentation)

Booking owns append-only staff notes on a Reservation (`request_engine.reservation_notes`,
migration `0002_reservation_notes`; guarantee `INV-APPOINTMENT-NOTES-001`). A note records
what front-desk staff or a staff-directed agent wants colleagues to know ("Viene con su hijo",
"Pidió factura con RNC", "Llamó: llega 10 min tarde").

| Operation | HTTP | Capability | Kind |
| --- | --- | --- | --- |
| `appointments_note_add` | `POST /v1/appointments/{reservation_id}/notes` | `appointments.annotate` (operator, low-impact write) | Command, `Idempotency-Key` required, no expected revision |
| `appointments_notes_list` | `GET /v1/appointments/{reservation_id}/notes` | `appointments.day_board` | Query, newest first, opaque cursor (`after`, `limit` 1..100, default 50) |

Both are projected as operator tools. Rules:

- Notes are immutable facts; a correction is a new note with `supersedes_note_id` pointing at an
  earlier note of the **same** Reservation (composite self-FK). UPDATE/DELETE are rejected by
  trigger; the runtime role holds only SELECT/INSERT.
- Body: trimmed, 1..1000 characters, no control characters except tab and newline
  (`domain/appointment_notes.py`, mirrored by a CHECK constraint).
- Author: the acting Principal; its kind (`human`/`agent`/`integration`/...) is read from the
  principal row, never from the caller, and checked again by trigger. `author_display_name` is the
  staff profile or agent display name resolved at read time (`request_read.reservation_notes_v1`).
- Any Reservation status is accepted (staff may document a cancellation). A note never advances
  `Reservation.revision`, so it cannot invalidate a concurrent reschedule/cancel. The command locks
  only the Reservation row `FOR KEY SHARE` (existence/tenant proof); no Resource or capacity root.
- Notes are internal: they are served only with the staff read `appointments.day_board`. The day
  board rows carry `note_count` and `latest_note` (`excerpt` <= 140 whitespace-collapsed chars,
  `author_kind`, `created_at`); calendar items carry `note_count`; `appointments_read` adds
  `note_count`/`latest_note` only when the caller also holds `appointments.day_board` (null for a
  subject-scoped caller).
- Each note emits audit and the PII-free outbox fact `reservation.note_added.v1`
  (`reservation_id`, `note_id`, `author_principal_kind`, `supersedes_note_id`), routed to the
  `day_board` change-feed topic.
- Clinic owners hold and can delegate `appointments.annotate` since `tenant-controller-v10`
  (migration `0003_tenant_controller_v10`; retained by the current v11); existing roots
  obtain it through the governed controller-policy adoption.
- Tags are deliberately **not** part of this model: notes first; a per-business tag vocabulary may
  come later as its own owner decision.

## Resource configuration edits (2026-10-25)

Guarantee `INV-RESOURCE-CONFIG-EDITS-001`, migration `0004_configuration_edits`.
Commands require `booking.manage_supply`, an `Idempotency-Key` and exact
`operations.manage_supply` authority (checked before idempotency); each appends
audit and a PII-free outbox fact (`resource.updated.v1`,
`resource.capabilities_replaced.v1`).

- **Rename**: `PATCH /v1/operations/resources/{resource_id}` (`booking_resource_update`)
  changes `resources.display_name` only (Discovery's public profile is separate).
  `expected_resource_availability_revision` is a precondition; a label is not
  availability-material, so the revision does not advance (concurrent renames by
  callers holding the same revision are last-writer-wins). Inactive Resources may
  be renamed.
- **Replace provided services**: `PUT /v1/operations/resources/{resource_id}/capabilities`
  (`booking_resource_capabilities_replace`). READ/PLAN/LOCK/VALIDATE/WRITE/EMIT:
  lock the Resource `FOR UPDATE` (the capacity root `guard_capacity_claim` also
  locks, so it serializes with Hold/Reservation claim inserts) -> revision CAS ->
  every capability must exist and be active in the tenant -> refuse with 409
  `resource_capability_held` while an active unexpired Hold claim on this
  Resource requires a removed capability (Holds are minutes long; retry) ->
  delete removed / insert added link rows (DELETE granted by 0004; the audit
  keeps previous/new sets) -> advance `availability_revision` exactly once when
  the set changed. Existing confirmed Reservations and their CapacityClaims are
  never cancelled, moved or rewritten; `retained_commitment_count` reports future
  ones still relying on a removed capability. Only future slot search and new
  claims stop selecting the Resource for removed capabilities (the claim guard
  still requires the link for every new or re-validated active claim); a
  reschedule selects a currently eligible Resource.
- **Remove a Resource-wide absence**: `booking_resource_exception_set` accepts
  `active` (default true); `active=false` with `exception_id` deactivates the
  saved row (kept for audit, `availability_revision` advanced). Inactive
  exceptions no longer affect slot search, and `booking_resource_exception_list`
  projects the real `active` value. The Resource must be active to change its
  exceptions, as before.

## Holder authority from an attested inbound contact (S4)

`appointments_book`, `appointments_cancel` and `appointments_reschedule` accept the
optional `X-RE-Inbound-Contact` header (`channels.attest_inbound_contact` required). Inside
the command transaction `require_subject_authority` first resolves
`request_engine.lock_inbound_contact_party_authority`: a current possession-verified own
contact point of the subject (`mode = holder_contact`) or of a Party holding an exact-scope
client-to-client Representation of the subject (`mode = party_representation`). Only when
that resolves nothing do the operator override and the Principal's own Representation
apply, unchanged. `consented_changes` is the published port the Requests consent envelope
uses to execute a holder-consented change; it never sets the override. See
`docs/architecture/third-party-identity.md`.

## Slot search filters

`appointments_find_slots` accepts optional `weekdays` (ISO 1 = Monday .. 7 = Sunday,
repeated or comma-separated) and `local_time_from` / `local_time_to` (`HH:MM`, from
inclusive, to exclusive) on the slot **start**, evaluated in the timezone of the slot's
Location (`domain/slot_filters.py`). The filter runs inside the slot enumeration, before
`limit` counts a slot, so a busy calendar months out returns the first matching slots in
one call; order stays earliest first. Invalid values or an empty range return 422.


## Holder secretary reads and booked-by (E1, E2, E6)

`appointments_list_mine` (`GET /v1/appointments/mine`, capability `appointments.read_own`)
lists the confirmed Reservations the attested sender holds, represents for
`appointments.manage` or booked from the same number within 180 days
(`adapters/db/holder_reservation_reader.py`); `appointments_read` accepts the same
header. A Reservation booked with the header stores `booked_by_contact_*` (immutable,
trigger-guarded) and, when the number has a current possessor, `booked_by_party_id`;
`require_subject_authority` grants `booked_by` manage authority over that Reservation
after the holder/representative paths. Every attested command first calls
`request_engine.attest_inbound_contact_possession` (E5). Contract:
`docs/architecture/third-party-identity.md`.

`appointments_overview_mine` (`GET /v1/appointments/mine/overview`, same capability,
header, window and limit rules) returns `{upcoming, last_visits}`: `upcoming` is exactly
the list above and `last_visits` the most recent attended visit (check-in, else served
completion) per visible subject and Offering. It is a second projection of the same
reader and sender scope rather than a change to `/mine`, whose bare-array response
existing consumers depend on.

## Patient-notice facts (0015)

Lifecycle Outbox facts carry `initiated_by` (`business` only for the operator override,
`customer` for the patient side, `operational_recovery`); a Resource schedule exception
of kind `unavailable` appends `booking.resource_unavailable.v1` and never cancels the
Reservations it covers.

**Patient reason.** `appointments_cancel` / `appointments_reschedule` bodies and
`booking_resource_exception_set` accept an optional `patient_reason` code
(`catalog/contracts/patient_reasons.py`: `doctor_unavailable`, `emergency`, `illness`,
`holiday`, `facility_issue`, `schedule_change`). It is recorded in the Outbox fact
(`reservation.cancelled.v1`, `reservation.rescheduled.v1`,
`booking.resource_unavailable.v1`), the audit details and the idempotency receipt (it is
part of the fingerprint only when given). Only a business change may carry it: after the
subject authority is resolved, a patient-side change with a reason raises
`PatientReasonNotApplicable` (422 `patient_reason_not_applicable`) before any write; a
resource exception that is not an active `unavailable` block rejects it as invalid input.
The free-text `reason` stays internal. `contracts/patient_notices.py` +
`adapters/db/notice_reader.py` expose the read-only facts Communications needs (service,
timezone, resources, affected Reservations, follow-up source with the CURRENT effective
`communications.follow_up_after_days`, the restore source of a released Reservation).
"Later Reservation" excludes no-shows. A malformed booking policy surfaces as the
contract error `NoticeFactsInvalid("booking_policy_invalid")` instead of a Booking
internal error. `PostgresFollowUpRecallGuard` implements Communications'
`FollowUpRecallGuard` port (dispatch-time re-check, run in the caller's transaction).
The lifecycle snapshot carries `timezone` (Location, else organization default, else
UTC) for patient quiet hours. See the Communications README.
