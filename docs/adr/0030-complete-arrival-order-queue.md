# 0030 — The complete arrival-order queue: modes, sessions, later days, notices and metrics

Status: Accepted (2026-11-15), by explicit product-owner decision of 2026-11-14
(`request-engine-app/docs/planes/fila-avisos-y-seguimiento.md` §9, F1–F10): «En RD
trabajamos principalmente por orden de llegada; el sistema debe permitirles seguir
trabajando como lo han hecho y organizar todo poco a poco, de manera automática.» «Nada
de trabajos a medias.» Implemented by migrations `0053_queue_sessions_days` and
`0054_tenant_controller_v20`. Engine side of F1–F8 and F10; F9 (rules by chat) uses the
existing policy operation. Acceptance is not a deployment certification.

## Context

Until now the queue only knew today's turn of the holder of the number: no sessions
(«la tanda de la mañana / de la tarde»), no turn for another day («le aparto el 12 del
jueves»), no turn for a daughter, no way for the desk to give a turn by phone, and a
service attended by arrival order still offered exact times. A closed day told the
appointments but left queue turns waiting, and the owner had no numbers to decide a cap.

## Decision

1. **Attendance mode per service (F1).** The booking policy of an offering version carries
   `attendance_mode`: `appointment` (default), `arrival` or `both`; stored only when not
   `appointment` (older policies keep their JSON and fingerprints). For `arrival`,
   `appointments_find_slots` and every timed booking path answer
   `409 offering_is_arrival_only` with `details.queues` (where to take a turn instead) and
   create nothing. Catalog reads expose the mode.
2. **Sessions (F2).** `queue_sessions` is configuration of one queue: ISO weekdays, local
   start, optional end (else until the next session), optional `turn_cap` and optional
   `remote_opens_at`. Two active sessions sharing a weekday never overlap and never share a
   name; removal only deactivates, and dropping a weekday or deactivating while active turns
   exist today or later is refused (`409 queue_session_has_active_turns`). A turn carries
   `queue_session_id` (immutable, same-queue composite FK); its number comes from a
   per-(queue, day, session) counter inside the INSERT (`queue_session_day_counters`), so
   the morning and the afternoon each start at 1; a queue without sessions keeps the day
   counter. The calling order puts the earlier session first, then admission (ticket
   order); appointments whose hour came and desk facts keep their precedence. A walk-in
   today joins the session that already started; a remote turn today the first session that
   has not ended.
3. **Later days (F3).** `service_queue_policies.advance_days` (0 = today only;
   `service_queues.default_advance_days` gives queues without a stored policy 0 if they
   existed before and 7 if created since). A later day needs `presence = remote`, a day
   within `advance_days` (`future_day_not_supported`, `beyond_advance_days`), a session
   that runs that day (`422 queue_session_required` lists them when there are several,
   `session_not_on_day`), an open day (`day_closed` with `closure_kind`: no session, no
   hours, a location closure or the professional's block covering the session) and the
   caps: the day cap and the session cap, each minus the walk-in reserve for remote turns.
   Refusals by a cap or by the day are recorded once per (principal, idempotency key) in
   `queue_turn_refusals` (no contact data) after the admission rolled back.
4. **A turn for another person, and by the desk (F4).** Same rule as appointments: with an
   attested inbound contact, the holder of the patient's own number; else a current
   client-to-client Representation of the patient (`appointments.book` authorizes
   `queue.join`, `appointments.manage` authorizes `queue.manage`; no new Representation
   scope; `lock_inbound_contact_party_authority` maps them); else, to take a turn, a
   patient whose own record lists the sender's number; else, to manage a turn, the number
   that took it while the patient holds no number of their own (180 days). Reads
   (`queue_ticket_status`, `queue_tickets_list_mine`) follow the same rule read-only. The
   desk gives a turn with `queue_turn_issue` (`queue.issue_turn`): the same day, session,
   cap and closed-day rules except the remote opening time and the per-number cap.
5. **The day before (F5).** Purpose `queue_turn_day_before` (reminders, WhatsApp, replyable
   with the new reply kind `queue_turn`) for tomorrow's waiting turns taken before today,
   from the policy's `day_before_notice_at` (local, default 16:00, null = off): number,
   session, planned/reported start and the range. A «no» is the patient leaving the turn
   (`queue_leave` with the notice's `expected_revision`); no answer keeps it.
   *Addendum 2026-11-16 (one line a day):* a turn of a later session is never told a time
   before its session starts, and the earlier session's waiting turns ahead of it go first —
   the range is the later of the whole line's range (counted from the day's first session
   start) and the one counted from its own session's start with only its session's turns
   ahead (`later_session_floor`). The staff read (`queue_staff_read`) carries each waiting
   turn's `estimated_call_at` from the same estimator, so the board and the patient agree.
   *Addendum 2026-11-17 (owner: «un rango en base al promedio»):* a queue with neither a
   configured duration nor 8 calls of its own no longer says only «N ahead»: its pace starts
   from `GENERAL_AVERAGE_MINUTES` (basis `general_average`, a cold start widened ±40 %) and
   blends its own calls from the first one, with no setup question. The ticket read and the
   notices carry `approaching_ahead` (policy `approaching_ahead_present`, 2 by default) so the
   conversation promises the remote patient the «ya casi» notice by that count.
   *Addendum 2026-11-17 (later the same day, owner: «preguntar en promedio más o menos de 15
   a 30 minutos», visitadores, «una hora antes»):* the policy keeps the owner's optional rough
   `minutes_per_patient` (the estimator's prior when said), `receives_visitors` and
   `visitor_minutes` (migration 0055; omitted on PUT = kept, so an older client never erases
   them); `approaching_lead_minutes` defaults to 60 and travels with the ticket and the
   notices; the owner metrics count `visitors_called` and `visitor_minutes` (each visitor's
   call to the next call, 1-90 min).
   *Addendum 2026-11-17 (owner: the way visitors are treated must fit each doctor, and only
   doctors have them):* `visitor_slot` (migration 0056) says when `visitor` turns are called:
   `between` patients (one every `visitor_every_n_patients`, the default and the order until
   now), all at the `start` right after the urgent entries, or all at the `end`. The order of
   a day without visitor turns is unchanged. Who sees the setting is a presentation choice of
   the app and the agent (doctors' practices only); the engine keeps one policy shape.
6. **Delays (F6).** `queue_session_delay_report` (`queue.report_delay`) appends an immutable
   `queue_session_delays` fact (latest wins; a session's fact wins over a whole-day fact,
   which moves only a start before it). The estimator, the ticket, the availability read
   and the notices use the reported start; every waiting turn of that day and session taken
   before the report gets one `queue_session_delayed` notice (it replaces the generic
   «not started yet» notice). The staff's free-text reason never reaches a patient.
7. **Closed days (F7).** The facts that already tell appointments (`catalog.location_closed.v1`,
   `booking.resource_unavailable.v1`) also release, in one transaction per closure with the
   queues locked in id order, every waiting turn whose whole session (or day) the range
   covers: status `cancelled`, an immutable `queue_entry_releases` fact (kind, closure,
   range, closed patient reason) and `queue.entry_released.v1`; each released patient gets
   one `queue_turn_released` notice (every verified contact point, like a cancelled day).
   A partial closure releases nothing (it is a delay). The worker chains both handlers of
   the same fact; both are idempotent.
8. **«Ya llegué» with today's appointment (F8).** `queue_join` in person with
   `reservation_id` from the holder's number: the appointment must be the patient's, at the
   queue's location/offering, not served, and of today; the arrival records its attendance.
   *Addendum 2026-11-20 (live bug: the desk checked in tomorrow's appointment at 6 p.m.):*
   the day rule now holds for every caller and both paths that link an appointment to a
   turn (`queue_check_in` and `queue_join`, desk, assistant or holder): the appointment's
   start in the queue's timezone must be on the turn's day (today for an arrival; early or
   late the same day is fine), otherwise `409 reservation_not_today` with
   `reservation_local_date` and `service_date`, and nothing is written. The holder's
   earlier refusal (`422 tenant_reference_not_usable`) became this code.
9. **Metrics (F10).** `queue_metrics_read` (`queue.read_metrics`): per day and session turns
   given (remote / in the room), called, served, absent, cancelled, released, first and last
   call, median minutes between calls and refused requests by reason, plus requests for
   another day refused within the window. `queue_turn_availability` (`queue.list`) answers
   open days, sessions, places left and reported starts, so nobody guesses.
    *Addendum 2026-11-25 (simulated week: 5 turns `cancelled`, 2 `no_show`, 0 served although
    the patients were seen):* the office only says «llama al siguiente» and starts no
    ServiceSession, so the day close found attended turns still `called` and closed them as
    `cancelled`. The close now ends a turn that was called and whose arrival is recorded as
    `completed` (migration `0059_queue_day_close_served`: `called → completed` admitted only
    in that close, without execution timestamps); called but never arrived stays `no_show`.
    `queue_call_next` is unchanged (it does not complete the turn called before: execution is
    Delivery's, `service_session_start` / `service_session_complete`), so `served` is exact
    live only for offices that record it and otherwise from the day close on.
10. **The assistant works like the secretary.** Every new capability has an agent risk class
    (`queue.configure_sessions` reversible write; `queue.report_delay` and
    `queue.issue_turn` low-impact writes; `queue.read_metrics` read), and the owner holds
    them in `tenant-controller-v20` (= v19 + those four, delegable, operational) so they can
    be handed to staff and the assistant. Existing businesses get them only through the
    platform-approved adoption v1–v19 → v20.

Lock order is unchanged: the service-queue row first (admissions, session configuration,
delays, closure release, calls), then entries, then counters inside the INSERT. No
provider I/O happens under these locks; notices are Communications tasks created after.

## Consequences

- Queue sessions, later-day turns and the new facts are tenant-RLS-forced tables owned by
  Queue; the three new purposes live in the Communications catalog (contract
  `docs/contracts/notification-purposes.json`).
- New HTTP operations: `queue_sessions_list`, `queue_session_create`, `queue_session_update`,
  `queue_session_deactivate`, `queue_session_delay_report`, `queue_turn_issue`,
  `queue_turn_availability`, `queue_metrics_read`. Changed: `queue_join` (`service_date`,
  `queue_session_id`, representation), ticket reads (session, planned/reported start,
  «ahead» for later days, representation), turn policy (`advance_days`,
  `day_before_notice_at`; omitted on PUT = keep the stored value), catalog offering reads
  and booking policy (`attendance_mode`).
- Not done here: the agent and app projections (they consume these contracts over HTTP),
  the owner's weekly proposal job (F10 agent side), a staff «move turn to another day»
  command (today the desk leaves and issues), and offering of alternatives inside the
  release notice (the assistant reads availability).

## Proof

`tests/e2e/test_offering_attendance_mode_http.py`, `tests/e2e/test_queue_sessions_days_http.py`,
`tests/modules/queue/test_turn_sessions.py`,
`tests/integration/v3_first_vertical/test_queue_session_cap_race.py`,
`tests/db/test_queue_turn_guards.py`, `tests/db/test_initial_controller_policy.py`,
`tests/db/test_tenant_controller_v9_adoption.py`.
