# Closure offers (T4): held alternatives after a closed day

Status: **implemented in the engine** (migrations `0024_closure_offers`,
`0025_tenant_controller_v14`). Product decision: `request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md` §4, §6 T4 (owner,
2026-11-10). Guarantee: `INV-CLOSURE-OFFER-001`. Proof:
`tests/e2e/test_closure_offers_http.py`.

## What it does

When a day is closed (Location hours exception) or a provider will not be there
(Resource schedule exception), staff (panel) or the owner's bot start **one run per
closure**. Each affected confirmed appointment becomes an item, nearest first. At its
paced send time the engine:

1. finds up to 3 alternative times (same service and Location, the same professional
   first, at most 2 per day, starting after the closure);
2. revalidates each exactly like `appointments_reschedule` and **holds** it as an
   ordinary `CapacityHold` with claims (the waitlist mechanism): nobody else can book it
   while the hold is active and unexpired;
3. writes one notice (`reservation_changed.closure_offer`, the held times in
   `render_context.alternatives`) through Communications; a pending generic
   `reservation_changed.day_closed` notice of the same closure for that patient is
   withdrawn, and the Outbox closure handler skips enrolled appointments;
4. schedules `answer_due` (3 h; 1 h when the closure starts within 36 h; or
   `answer_minutes`) and `holds_expire` (`hold_hours`, default 12, never later than
   30 min before a held time).

| item status | meaning |
|---|---|
| `queued` | waiting for its paced send |
| `offered` | times held, notice written |
| `moved` | patient (or staff for them) took a held time |
| `declined` | «ninguna me sirve»: holds released; the assistant searches normally |
| `call_list` | staff must call: `no_answer`, `not_delivered`, `no_alternatives`, `sending_stopped` |
| `resolved` | staff recorded the call (`rescheduled`, `cancelled`, `unreachable`, `kept`, `other`) |
| `skipped` | the appointment changed or was cancelled before its send |

## Operations

| operationId | who | capability |
|---|---|---|
| `appointments_closure_offers_start` `POST /v1/appointments/closure-offers` | HUMAN staff, or an agent with `authority_party_id` (operational Representation of the business Party: `operations.manage_profile` for a closed day, `operations.manage_supply` for a provider block — whoever may close it may offer) | `appointments.closure_offers_start` |
| `appointments_closure_offers_list` / `_read` | staff | `appointments.closure_offers_read` |
| `appointments_closure_offers_stop` | HUMAN staff | `appointments.closure_offers_manage` |
| `appointments_closure_offer_resolve` | HUMAN staff | `appointments.closure_offers_manage` |
| `appointments_closure_offer_read` `GET /v1/appointments/{id}/closure-offer` | the patient's assistant (X-RE-Inbound-Contact) or staff | `appointments.read` + subject authority |
| `appointments_closure_offer_accept` / `_decline` | same | `appointments.reschedule` + subject authority |

The patient assistant never starts a run: it does not hold the business Party
Representation (the owner's bot uses the same AGENT principal today but sends
`authority_party_id`). Under a staff member's delegation (`X-RE-Delegation-ID`,
`staff-delegation-via-agent.md`) the agent acts as that person: start runs in operator
mode and stop/resolve are admitted like HUMAN staff. Accept is a reschedule into the held time: same subject authority,
revision and served rules; the event is `reservation.rescheduled.v1` with
`initiated_by` `customer` (no business notice) or `business` (staff on the phone: the
patient gets the usual «le movimos la cita»).

## Pacing and WhatsApp risk (anti-ban, not a limit on model calls)

* The engine paces the sends: the first item 0-30 s after the organization's last queued
  send, every next one 60-120 s later (deterministic per item) → about 30-60 per hour
  per organization number, across concurrent runs.
* `apps/channels` adds «escribiendo…», varied wording and its daily ceilings, refuses the
  offer on a linked (WAHA) number when the patient never wrote (no prior conversation),
  reports WhatsApp errors 463/475 as `error_code = whatsapp_warning` and then refuses
  further automated sends on that number (`whatsapp_paused`).
* Before every send step the engine checks `communication_deliveries` for those codes
  since the run started (`PostgresWhatsAppWarningProbe`); on the first one the run stops
  (`stop_reason = whatsapp_warning`) and every not-yet-sent item goes to the call list.
* A failed notice (`communication.task_failed.v1`) moves an offered item to the call list;
  a delivered one records `delivered_at`. Read receipts stay in `apps/channels` (per
  CommunicationTask id, `notice_task_id`).

## Locks

* send step: item FOR UPDATE → run FOR SHARE → Reservation FOR UPDATE → (savepoint per
  option) Resources/assignments as in reschedule → hold + claims (capacity triggers are
  the backstop: a lost race skips that option);
* accept: Reservation FOR UPDATE → subject authority → item FOR UPDATE → slot + hold FOR
  UPDATE → release the hold → reschedule revalidation into it (a stale option rolls the
  whole answer back and the hold stays);
* expiry / resolve / decline: item FOR UPDATE → holds → Resources.

No network I/O happens inside these transactions; the notice is written after the holds
commit, and a retried send step only re-writes the deduplicated notice.

## Not done / known limits

* The staff call list lives in the panel; posting it to the team WhatsApp group is T5.
* An offer whose generic `day_closed` notice was already **delivered** before the run
  started still goes out (it is the «otro día» follow-up that notice promised).
* Holds keep blocking their times until `holds_expire` even if the patient rebooks by
  another path (the expiry or a staff resolve releases them).
