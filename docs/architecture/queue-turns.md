# Queue turns: number, presence, honest range and notices

Status: implemented on 2026-11-11 (design `fila`, phases Q0, Q1 and Q2). Migrations
`0026_queue_turns`, `0027_tenant_controller_v15`, `0028_queue_estimates_notices` and
`0029_queue_day_scopes` and `0030_queue_arrival_guard`; desk order facts, the
patient's step-out and the desk's return of a called turn (F7g) in `0031_queue_order_facts`,
`0032_tenant_controller_v16`, `0033_queue_entry_returns` and `0034_tenant_controller_v17`,
specified in `docs/v3/44-queue-order-facts.md`. Owner: Queue (turns, order, estimate), Communications (notice
tasks), Booking (the attendance primitive).

## What the client gets

From WhatsApp (the agent, with `X-RE-Inbound-Contact`) or the desk:

- a **readable number** per queue and service day (`ticket_number`, 1..n, never reused,
  nobody renumbered);
- **how many are ahead**, split into present (`on_site`) and remote;
- «**van por el …**» (`now_serving_number`, the last called number of the day);
- an **advisory range**, never an exact time, with the recommended arrival time;
- notices: «ya casi le toca», «cambió la hora estimada», «es el próximo», «le están
  llamando», «la consulta aún no ha empezado» and «hoy no habrá consulta».

## Model (migration 0026)

`queue_entries` gains `service_date` (local day of the queue's location, else the
organization default timezone, else UTC), `ticket_number`, `joined_presence`
(`remote` | `on_site`), `joined_via` (`staff` | `agent` | `self`),
`joined_contact_point_id`, `arrival_lead_minutes`, `passed_while_remote_at` and
`day_closed_at`. Presence is derived: `arrived_at IS NULL` means the client is not in the
room; the transition guard keeps service day, number and joined presence/via/contact
immutable and forbids erasing a recorded arrival (0030; 0026 froze the arrival instant
itself, which over-constrained re-timed fixtures). A BEFORE INSERT trigger takes the number from `queue_day_counters` with
`INSERT .. ON CONFLICT DO UPDATE` (a row lock: concurrent admissions get consecutive
distinct numbers; a rolled-back admission rolls its number back). One active entry per
subject, queue **and day**. `service_queues.resource_id` names the professional of the
queue (optional). `service_queue_policies` stores an owner policy; without a row the
owner defaults apply.

## Owner defaults (2026-11-10/11; `queue/domain/turn_policy.py`)

| key | default | meaning |
|---|---|---|
| `ordering` | `appointment_first` | a present patient whose appointment hour has come goes first (by appointment start); everyone else by number |
| `remote_tickets` | on | turns from WhatsApp |
| `remote_open_at` | null | remote turns open at the clinic's opening time (location hours of the day); not after the last closing |
| `on_site_reserved_percent` | 30 | of `daily_cap`, kept for walk-ins (no cap = nothing to reserve; see limits) |
| `daily_cap` | none | |
| `max_tickets_per_contact_per_day` | 2 | across the business's queues |
| `missed_turn` | `keep_place` | a remote turn passed while away is first again on arrival |
| `approaching_ahead_present` | 2 | «ya casi» when 2 remain ahead (professional started) |
| `approaching_lead_minutes` | 60 | or within the client's own `arrival_lead_minutes` when longer («venga una hora antes», owner 2026-11-17; was 45 and the client's own replaced it) |
| `max_auto_notices_per_ticket` | 4 | a cancelled day is told regardless |
| `visitor_every_n_patients` | 3 | a visitor turn (visitador médico) after every n patients; 0 = after all (F7g) |
| `minutes_per_patient` | null | the owner's rough minutes per patient (guided setup, 2026-11-17): the estimator's prior when set; omitted on PUT = kept |
| `receives_visitors` | true | read by the assistant: «no» answers a visitor alone, without bothering the doctor; the order still follows the visitor turns the desk marks; omitted on PUT = kept |
| `visitor_minutes` | null | about how long one visitor takes, informational; omitted on PUT = kept |
| `visitor_slot` | `between` | when visitor turns are called: `between` patients (every `visitor_every_n_patients`), all at the `start` (after urgent entries) or all at the `end`; omitted on PUT = kept (2026-11-17, migration 0056) |

An appointment booked with `visit_kind: medical_visitor` (booking, migration 0057) becomes a
`visitor` turn when it is checked in (`queue.check_in`) or arrives (`queue.join` with its
`reservation_id`), unless the desk sends its own priority. The kind is read once, at
admission: `appointments_change_visit_kind` corrects it only before arrival (after it, the
desk moves the turn with `queue_entry_set_priority`).

`queue_service_policy_read` / `queue_service_policy_update` (GET/PUT
`/v1/queues/{queue_id}/policy`, capabilities `queue.read_configuration` /
`queue.configure_policy`, `expected_revision` 0 stores the first row).

## Order and «ahead» (`queue/adapters/db/turn_order.py`)

One definition serves `call_next`, the skip head check, `queue.status`, the client ticket,
the staff read (`order_position`), the notices and the live-capacity customer read (B2).
Base: waiting entries of today, ordered by (appointment whose hour came, by start) then
(admission, id) — with `lose_place`, a passed remote turn by its arrival. F7g derives
from that base the desk's priority tiers (urgent, preferential), the visitor spacing and
the manual placements (`queue/domain/turn_ordering.py`, `docs/v3/44-queue-order-facts.md`);
with no fact the base order is the order. «Ahead» excludes entries parked by an active recall hold and
includes skipped ones (a skip defers one call). `call_next` takes the first **present**,
unheld, unskipped entry and stamps `passed_while_remote_at` on the remote turns it passed;
the professional never waits for someone at home.

## Operations (Q1)

| operationId | route | capability |
|---|---|---|
| `queue_join` | POST `/v1/queues/{id}/join` (`presence`, `arrival_lead_minutes`, header) | `queue.join` |
| `queue_ticket_status` | GET `/v1/queue-entries/{id}/ticket` | `queue.status` |
| `queue_tickets_list_mine` | GET `/v1/queue-tickets/mine` (header required) | `queue.read_own` |
| `queue_ticket_arrive` | POST `/v1/queue-entries/{id}/arrive` | `queue.arrive` |
| `queue_recall_hold` / `queue_release_recall_hold` | POST `/v1/queue-entries/{id}/recall-hold` (`/release`), header = holder mode (F7g) | `queue.recall_hold` / `queue.release_recall_hold` |
| `queue_entry_place` / `queue_entry_set_priority` | POST `/v1/queue-entries/{id}/place` / `/priority` (desk, F7g) | `queue.place` / `queue.set_priority` |
| `queue_entry_return_to_waiting` | POST `/v1/queue-entries/{id}/return-to-waiting` (a called patient not at the desk; `keep_place` / `next` / `end`, F7g) | `queue.return_to_waiting` |
| `queue_leave` | POST `/v1/queues/{id}/entries/{entry}/leave` (header) | `queue.leave` |

The ticket the client and the assistant read (`QueueTicketView`, from `queue_ticket_status`
and `queue_tickets_list_mine`) also carries read-only rules of the turn's own queue:
`approaching_ahead`, `approaching_lead_minutes` and `missed_turn` (`keep_place` |
`lose_place`, audit 2026-12-01: the assistant tells «llego tarde» that rule without the
operator-only `queue.read_configuration`). No new authority or operation.

With `X-RE-Inbound-Contact` the subject must be the Party that currently possesses the
sender's own number (`lock_inbound_contact_party_authority` accepts `queue.join` and
`queue.manage` for the holder only, and since F7g `queue.recall_hold` /
`queue.release_recall_hold` for «salgo un momento» / «ya volví»; turns for another person
are not supported yet).
A remote `queue_join` checks, under the queue lock: intake not stopped (B3), remote turns
on, opening time, daily cap, remote cap, turns per number; only today
(`future_day_not_supported`). Desk check-in of a person who holds a remote turn marks that
same turn present (even with intake stopped: it is not a new admission).

## Service day (B4)

Admissions and calls close the queue's past days under the queue lock, and the worker's
`queue_day` stream does it every minute for queues nobody touches
(`request_cmd.find_queue_day_scopes`, identities only): never arrived → `no_show`
(called or not), called and present → `completed`, present but never called →
`cancelled`, `serving` is left to staff. `queue.day_closed.v1` carries the three counts
(`remote_never_arrived`, `present_not_served`, `called_and_present`).

*Called and present → served (2026-11-25, migration `0059_queue_day_close_served`).* An
office that only says «llama al siguiente» never starts a ServiceSession, so a week of
attended patients had ended `cancelled` and the owner's numbers said nobody was seen. The
close now ends a turn that was called and whose arrival is recorded as `completed`,
without execution timestamps (`service_started_at`, `completed_at` stay NULL;
`day_closed_at` says who closed it). PostgreSQL admits `called → completed` only in that
close. During the day nothing changes: `queue_call_next` does not touch the turn called
before, and a visit is `serving` / `completed` live only through Delivery
(`service_session_start` on the called turn, then `service_session_complete`); a called
patient who is not there is `queue_mark_no_show` or returned to waiting.

## Attendance (B1)

Physical admission with a Reservation (check-in, on-site join, arrival of a remote turn)
calls Booking's `request_cmd.record_reservation_queue_arrival`: attendance `checked_in`
(`source_key = queue:arrival`; an automatic `scheduled:no_show` is reverted), Reservation
revision bump, pending Booking lifecycle actions cancelled (the no-show evaluation),
`reservation.checked_in.v1`. `evaluate_no_show` also refuses to mark a patient who is
present in a queue (backstop).

## Estimator v2 (Q2; `queue/domain/turn_estimate.py`)

Observation: interval between consecutive calls of the queue on the same day, when the
later patient was already present at the earlier call and the earlier one was not a
no-show (60 s – 90 min: a longer gap with people waiting is a pause, not the pace; last
200 in 60 days). Without a configured service duration the prior is a general average
(`GENERAL_AVERAGE_MINUTES`, basis `general_average`, cold start ±40 %) until 8 calls are
observed (owner decision 2026-11-17; before it, only «N ahead»). When the owner said a rough
minutes per patient (policy `minutes_per_patient`), that figure ×1.15 is the prior instead
(basis `configured_duration`), ahead of the service's configured duration. Center = mean clipped at Q3+3·IQR (a wait is a
sum: the median under-estimates it), sigma = max(IQR/1.35, clipped deviation). Shrinkage
to the configured service duration ×1.15 with weight 8; with fewer than 8 observations
the basis is `configured_duration` and the range widens to ±40 %.
Professional's usual lateness (median first call − opening, same weekday, ≥ 3 days);
remote no-show rate (prior 0.15, weight 20). Range: likely ± sigma·√(k+1), 1.28 early and
1.645 late (85 % nominal; the design's 1.0/1.28 reached only 72 % in the seeded
simulation), rounded to 5 minutes, at least 20 minutes wide. Recommended arrival: when
`approaching_ahead_present` remain, minus 10 minutes, never before opening or now.
No time told (`earliest_at`, `likely_at`, `latest_at`, `recommended_arrival_at`) is before
now rounded up to 5 minutes, nor, while the professional has not called anyone, before the
start of the day; a later session's turn is floored at its own session's start even when
the whole line's range is the later one (2026-11-25: a turn 1 of an 8:00 session was told
«entre 7:45 y 8:15» and a turn taken at 9:07 «estar aquí a las 9:05»; the clamp to now was
rounded down afterwards and the start only floored the centre of the range).
Every range told to a client (ticket read through the channel, notice) is logged in
`queue_estimate_log`; when fewer than 70 % of a queue's last-14-day calls fell inside the
last range told (≥ 20 calls), sigma is widened by 0.85/coverage (at most ×2). Advisory
only: the log never feeds order, policy or authority.

## Notices (Q2)

`queue/adapters/db/turn_notice_reader.py` decides what is due; the worker composes it
with Communications' `PostgresQueueTurnNoticeIntent` (dedupe per turn and purpose, the
per-turn cap under an advisory lock, WhatsApp only unless the owner configured the
purpose, a cancelled day on every channel). Triggers: `queue.entry_called/arrived/joined/
checked_in/cancelled.v1` and the `queue_day` stream every minute. Since F7g also
`queue_hold_return` (a client who stepped out is almost next, once per hold; its
`render_context` is in `docs/v3/44-queue-order-facts.md` §6). Purposes, template keys
and `render_context` are listed in the channels plan
(`request-engine-app/docs/planes/fila-avisos-y-seguimiento.md`). Channels holds a notice
while a person of the team has the chat or the patient wrote in the last two minutes.

## The complete queue (ADR 0030, migrations `0053`, `0054`)

Decision and rules: `docs/adr/0030-complete-arrival-order-queue.md`. In short:

| piece | operation (capability) | notes |
|---|---|---|
| F1 attendance mode | booking policy `attendance_mode` (`catalog.*` policy command) | arrival-only: `409 offering_is_arrival_only` on every timed path |
| F2 sessions | `queue_sessions_list` (`queue.read_configuration`), `queue_session_create` / `_update` / `_deactivate` (`queue.configure_sessions`) | number per (queue, day, session); earlier session called first |
| F3 later days | `queue_join` with `service_date` / `queue_session_id`; `queue_turn_availability` (`queue.list`) | policy `advance_days`; refusals counted in `queue_turn_refusals` |
| F4 another person / desk | `queue_join`, ticket reads, `queue_leave` with representation; `queue_turn_issue` (`queue.issue_turn`) | same rule as appointments |
| F5 day before | notice `queue_turn_day_before` (reply kind `queue_turn`) | policy `day_before_notice_at`; «no» = `queue_leave` |
| F6 delay | `queue_session_delay_report` (`queue.report_delay`) | notice `queue_session_delayed`; estimator uses the reported start |
| F7 closed day | worker on `catalog.location_closed.v1` / `booking.resource_unavailable.v1` | releases covered waiting turns; notice `queue_turn_released` |
| «no vino» rebook offer | worker on `queue.entry_no_show.v1` (`queue_mark_no_show`, `queue.mark_no_show`) | one same-day notice `queue_turn_no_show` (reply kind `queue_turn`), never on a closed day; owner decision 2026-11-30, INV-NO-SHOW-REBOOK-001 |
| F8 arrival with appointment | `queue_join` `presence = on_site` + `reservation_id` from the holder | today's appointment only; marks attendance |
| appointment day (every caller) | `queue_check_in` and `queue_join` with `reservation_id` | the appointment's local start date (queue timezone) must be the turn's day, today for an arrival; else `409 reservation_not_today` (2026-11-20) |
| F10 metrics | `queue_metrics_read` (`queue.read_metrics`) | per day and session |

With sessions, «van por el …» (`now_serving_number`) and the professional's start are the
turn's own session's. The staff list `queue_staff_read` (`GET /v1/queues/{id}/staff`,
`queue.staff_read`) gives each entry `queue_session_id` and `session_display_name` (and
`service_date`) and takes an optional `service_date` (default today; a later day within
`advance_days`; otherwise `422 queue_day_range_invalid`). Ticket reads add `queue_session_id`, `session_display_name`,
`planned_start_at` and `reported_start_at`, and give «ahead» for later days too.

## Waiting-room screen (2026-11-26, migrations `0060`, `0061`)

Owner decision: `request-engine-app/docs/planes/pantalla-de-sala-de-espera.md` §13.4 (the
app owns screens, pairing and promotions; the engine owns the queue facts and who may
read them).

| piece | operation (capability) | notes |
|---|---|---|
| screen settings | `queue_display_settings_set` — `PUT /v1/queues/{id}/display-settings` (`queue.configure`, `Idempotency-Key`, `expected_revision`, `authority_party_id` with `operations.manage_supply`) | full replacement of `resource_id` (an active Resource of the business; `422 tenant_reference_not_usable` otherwise), `display_code` (`^[A-Z]{1,2}$`, unique among the business's active queues: `409 queue_display_code_taken`), `room_label` (1-40), `ticket_numbering` (`per_session` default, `per_day`), `display_names` (`none` default, `short`); an identical request keeps the revision; fact `service_queue.display_settings_changed.v1` |
| settings in reads | `queue_list` (`ServiceQueueView`) and `queue_service_queue_configuration_list` / `_read` | the five fields, additive |
| display read | `queue_display_read` — `GET /v1/queues/{id}/display` (`queue.display_read`, operational query, tool audiences operator/system) | today only: `called` (max 5, most recent first), `next` (present, unheld waiting turns in `call_next` order, max 5), counts, `open`, `starts_at`, `delay`, doctor and location names; `short_name` only with `display_names = short`; another business's queue is `404 queue_not_found`; `Cache-Control: no-store` |
| ticket code | `ticket_code` in `QueueTicketView` (with `now_serving_code`), in the staff list entries and in the turn-notice `render_context` (with `display_code`) | `display_code` + `ticket_number` («B7»), or the bare number |
| per-day numbering | trigger `assign_queue_ticket_number` | with sessions and `per_day`, the turn takes the day counter, never below a number the day already gave (a mid-day switch never repeats a number); `per_session` and queues without sessions are unchanged |
| live signal | change topic `queue_display` (`queue.display_read`) | the same queue/service-session facts as `queue`, named by queue only (`resource_type = service_queue`, `resource_id = queue_id`) |

Display read, field by field:

- `open`: the queue is active and today is not closed (location with hours but none
  today, a queue with sessions none of which runs today, or a location/doctor closure
  covering the session window). Intake control (`accepting`) is a different decision and
  does not change `open`.
- `starts_at`: planned start of the current-or-next session today (else the day's
  opening); `delay.starts_at` is a later start the desk reported (`queue_session_delays`).
- `waiting_count`: waiting turns of today already in the room; `in_service_count`:
  serving; `served_count`: completed today.
- `short_name`: first given name + first letter of the first surname + «.» (four or more
  words: the third word; two or three: the second; particles skipped); a name with a
  digit yields `null`. Computed in the engine (`queue/domain/display.py`); the patient's
  name is selected only when the queue chose `short`.

The screen's engine credential is an INTEGRATION Principal provisioned by a HUMAN owner
with only `queue.display_read` (`tenant-controller-v21` makes it delegable for owners);
see `docs/architecture/initial-controller-policy.md` §v21 for the exact calls.

## Not done / limits

- Waiting-room screen: a call does not record a station/window (phase 2 of the plan);
  display-settings changes and delay reports are not on the change stream (the BFF
  re-reads on its periodic refresh); one display read per queue (the app aggregates
  several queues and businesses).
- Arrival windows (Q4), the owner's weekly proposal (agent side of F10),
  a staff «move this turn to another day» command (the desk leaves and issues).
- The walk-in reserve applies only with a `daily_cap` or a session `turn_cap` (the
  estimator's day capacity is not used for it yet).
- Pace is per queue, not per professional across queues; resource activities are not
  excluded from intervals yet.
- `queue_day_cancelled` is detected from an active location closure only (not a resource
  schedule exception).
