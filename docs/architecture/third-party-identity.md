# Third-party identity and holder authority (F1)

Status: **implemented in the engine** (migrations `0009_party_third_party_authority`,
`0010_third_party_consent`, `0011_holder_secretary_authority`,
`0012_holder_request_authority`, `0013_holder_waitlist_authority`). Product direction:
`request-engine-app/docs/planes/identidad-terceros-y-contactos.md` (phase F1) and
`request-engine-agent/docs/diseno-secretaria-y-cotizaciones.md` (E1–E7, see
"Holder secretary contract" below). Guarantees: `INV-CONTACT-POSSESSION-001`,
`INV-PARTY-REPRESENTATION-001`, `INV-PARTY-RELATIONSHIP-001`,
`INV-THIRD-PARTY-CONSENT-001`, `INV-CHANNEL-POSSESSION-001`,
`INV-RESERVATION-BOOKED-BY-001`, `INV-HOLDER-RESERVATIONS-001`, `INV-SLOT-FILTER-001`,
`INV-CATALOG-PRODUCT-OFFERING-001`, `INV-HOLDER-REQUEST-AUTHORITY-001`,
`INV-HOLDER-WAITLIST-AUTHORITY-001`, `INV-COMMUNICATION-SUMMARY-001`.

## Model in one paragraph

A registered phone number alone grants nothing. `verified` on a contact point still only
means "an operator entered it". A separate **possession** state says either "staff checked
that this Party holds this number" (`staff_attested`) or "this WhatsApp number wrote to
us and only one Party lists it as its own" (`channel_attested`, E5, lapses after 180 days
of silence); at most one Party per tenant can hold a given number as its
own, and a number saved on somebody else's record is marked `belongs_to_party_id`. A
trusted channel adapter tells the engine which number an inbound message came from
(`X-RE-Inbound-Contact`); inside the Booking transaction that is authority **only** when
it matches a current possession-verified own contact point: for its own Party
(`holder_contact`) or, through a staff-granted, exact-scope, expiring client-to-client
Representation, for the represented Party (`party_representation`). Relationships
(partner, guardian, child, caregiver, emergency contact) are informative and grant
nothing. A third party with no authority can only *ask*: the engine records the request
and messages the holder; the holder's yes, attested from the holder's own number,
executes the change with the holder's authority.

## What the WhatsApp agent should call

1. **Grants.** Add `channels.attest_inbound_contact`, `requests.request_third_party_consent`,
   `requests.respond_third_party_consent`, `requests.read_third_party_consent`,
   `appointments.read_own` and `parties.read_relationships` to the agent's authority and
   policy. Keep
   `appointments.subject_override` until the migration below is verified in production,
   then remove it.
2. **Every appointment command for a customer** (`appointments_book`,
   `appointments_cancel`, `appointments_reschedule`): send
   `X-RE-Inbound-Contact: whatsapp:<sender E.164>`, copied from the `apps/channels`
   `message.received` sender (canonical `+` form, never from model text). The engine tries
   the holder's authority first and audits `subject_authority.mode = holder_contact` (or
   `party_representation`, with `acting_party_id` and `party_representation_id`). While
   the agent still holds the override, an unproven sender falls back to `operator` mode;
   once the override is removed it gets `403 subject_authority_required`, which the agent
   turns into "a person will help you" or a consent request.
   Errors: `403 capability_required` (header without the grant), `400 inbound_contact_invalid`.
3. **"Es para mi esposo / muévele la cita"** (sender is not the holder):
   `POST /v1/third-party-consent-requests` (`third_party_consent_request`) with the sender
   header and `{reservation_id, expected_reservation_revision, action: "cancel" |
   "reschedule", option_id (reschedule, from appointments_find_slots), requester_display_name,
   reason?, expires_in_minutes? (15..10080, default 1440)}`. Answer the third party
   "quedó pedido; el titular tiene que confirmarlo", never "quedó cambiado".
   Outcomes: `201 status=pending`; `409 holder_unreachable` (holder has no
   possession-verified WhatsApp: hand over to a person); `409 consent_not_required`
   (the sender can act directly); `409 consent_request_pending`;
   `409 appointment_not_changeable`; `422 consent_request_invalid`.
4. **The holder answers** the `third_party_consent` template on WhatsApp: the agent calls
   `POST /v1/third-party-consent-requests/{id}/respond` (`third_party_consent_respond`)
   with the **holder's** sender header and `{response: "accepted" | "declined",
   expected_revision}`. Result `status`: `executed` (with `outcome_reservation_revision`),
   `execution_failed` (`outcome_code`, e.g. `appointment_option_unavailable`,
   `reservation_changed`, `holder_authority_unavailable`), `declined` or `expired`.
   `403 holder_contact_required` means the answer did not come from the holder's own
   verified number. Retrying with the same `Idempotency-Key` is safe and never changes the
   appointment twice; a request left `accepted` (crash) is resumed by retrying.
5. **Status**: `GET /v1/third-party-consent-requests/{id}` (`third_party_consent_read`).
6. **Slot search filters** (owner-approved follow-up, `INV-SLOT-FILTER-001`):
   `appointments_find_slots` takes `weekdays=2` (ISO, repeatable or `2,4`) and
   `local_time_from=08:00&local_time_to=12:00` (location timezone, to exclusive). The
   filter applies before `limit`, so one call over a long window replaces paging in
   14-day windows; keep the code-side filter only as a fallback.

The MCP tool gateway never forwards `X-RE-Inbound-Contact`; tool calls run without
holder authority.

## What the app (panel/BFF) should call

All are HUMAN-staff-only (an AGENT holding the capability is refused with
`403 party_authority_staff_only`), idempotent, audited, under `/v1/parties`:

| Purpose | operationId | Capability |
| --- | --- | --- |
| Mark a number primary/alternate, or as belonging to another Party | `parties_classify_contact_point` | `parties.classify_contact_point` |
| Record "I checked the cédula: this number is theirs" | `parties_verify_contact_possession` | `parties.verify_contact_possession` |
| Withdraw it (lost phone, recycled number) | `parties_withdraw_contact_possession` | same |
| Record / revoke a relationship | `parties_relationship_record`, `parties_relationship_revoke` | `parties.manage_relationships` |
| Let a Party act for another (guardian of a minor, authorized spouse) | `parties_representation_grant`, `parties_representation_revoke` | `parties.manage_representations` |
| Show relationships and who may act for whom | `parties_relationships_list` | `parties.read_relationships` |

`parties_lookup` and the contact-point views now also return `role`,
`belongs_to_party_id`, `possession_verified` and `possession_verified_at`. Business
policy "accept third-party requests or not" can switch the `third_party_consent`
purpose off with `communications_configure_channel_policy`.

## Holder secretary contract (E1–E11)

Final engine contract for `request-engine-agent/docs/diseno-secretaria-y-cotizaciones.md`.
Every call that acts on a customer sends `X-RE-Inbound-Contact: whatsapp:<sender E.164>`
(from the channel event, never from model text) and needs
`channels.attest_inbound_contact`. Authority modes in audits and listings:
`holder_contact`, `party_representation`, `booked_by`, `operator` (override),
`representation` (Principal's own).

| # | operationId | Method and path | Capability | Contract |
| --- | --- | --- | --- | --- |
| E1 | `appointments_list_mine` | `GET /v1/appointments/mine?window_start&window_end&limit` | `appointments.read_own` (query, grantable to AGENT) | Header required, else `400` (detail starts with `inbound_contact_required`). Window default now → now + 182 days; wider → `422`; `limit` 1..50 (default 20). Earliest first, confirmed only. Item: `id`, `revision`, `status`, `start_at`, `end_at`, `offering {offering_version_id, offering_key, display_name}`, `subject_party_id`, `subject_display_name`, `location_id`, `authority_mode` (`holder_contact` / `party_representation` / `booked_by`). `Cache-Control: no-store`. |
| E2 | `appointments_read` | `GET /v1/appointments/{id}` | `appointments.read` | With the header, readable when the sender holds, represents (`appointments.manage`) or booked it (same rules as E1); otherwise unchanged (override or Principal Representation, else `403 subject_authority_required`). |
| E3 | `third_party_consent_request_by_holder_contact` | `POST /v1/third-party-consent-requests/by-holder-contact` | `requests.request_third_party_consent` | Header = the third party (required, `400` otherwise). Body `{holder_contact: "whatsapp:+E164", hint: {local_date, offering_key?}, action: "cancel"|"reschedule", desired?: {local_date, local_time "HH:MM"}, requester_display_name, reason?, expires_in_minutes? (15..10080, default 1440)}`; reschedule requires `desired`, cancel forbids it (`422 consent_request_invalid`). **Always `202 {"status": "accepted"}`** for a well-formed request: a request is created and the holder messaged only when the holder's number is currently possessed and exactly one upcoming confirmed appointment of that Party falls on `hint.local_date` in the location timezone (and matches `offering_key`). `desired` is resolved when the holder accepts: a slot of the same offering version at that local time at the same location, else `execution_failed` with `appointment_option_unavailable`. |
| E4 | `third_party_consent_list_mine` | `GET /v1/third-party-consent-requests/mine?status=pending` | `requests.read_third_party_consent` | Header = the holder (required). Pending, unexpired requests of the current possessor of that number: `consent_request_id`, `expected_revision`, `action`, `requester_display_name`, `appointment {reservation_id, start_at, offering_display_name}`, `proposed_start_at` (option-based requests), `desired {local_date, local_time}` (E3 requests), `expires_at`. Answer with `third_party_consent_respond`. |
| E5 | (no new operation) | `appointments_book/cancel/reschedule` and `parties_register` with the header | existing | The sender's WhatsApp contact point becomes `channel_attested` possession only if exactly one active Party lists the number as its own and nobody possesses it. A shared family number (two Parties listing it) is never attested: use E6 or staff tools. Each attested command refreshes it; **after 180 days without an attested command it lapses**, grants nothing, is not refreshed and does not move to another Party (recycled numbers); staff withdraw it (`parties_withdraw_contact_possession`) or verify the number (`parties_verify_contact_possession`). `staff_attested` never lapses. Queries never attest. |
| E6 | (no new operation) | `appointments_book` with the header | existing | The Reservation stores the booking contact (immutable) and its possessor Party if any. The same number may then read, cancel and reschedule **that** Reservation (`booked_by`), for 180 days after booking, even when its Representation only covers `appointments.book` or it booked with the override. |
| E7 | `catalog_manage_offerings` | `POST /v1/catalog/offerings` | `catalog.manage` | `duration_minutes` optional when `bookable=false` and `requestable=true`; optional `unit_label` (1..40, stored in `public_data.unit_label`); the per-unit price is `catalog_offering_booking_terms_configure` (amount, currency). Such products are never bookable (`appointments_find_slots` → `409 offering_not_bookable`). |
| E8 | `requests_submit` | `POST /v1/requests/definitions/{request_key}/submit` | `requests.submit` | Optional header = the customer writing. With it, the named `requester_party_id` needs no `requests.party_override` when the sender currently possesses that Party's own number (the submit first attests, E5); audited `subject_authority`-style as `holder_contact`. Another number, a shared family number or a representative → `403 party_authority_required` (unless the actor also holds the override). Body unchanged: `{definition_version, payload, requester_party_id?, recipient_party_id?, participants?, correlations?}`; `201` with `{request_key, definition_version, request}`. |

| E9 | `waitlist_join`, `waitlist_leave`, `waitlist_accept_offer`, `waitlist_decline_offer` | `POST /v1/waitlist`, `POST /v1/waitlist/{waitlist_entry_id}/leave`, `POST /v1/waitlist/offers/{slot_offer_id}/accept`, `POST /v1/waitlist/offers/{slot_offer_id}/decline` | `waitlist.join`, `waitlist.leave`, `waitlist.accept_offer`, `waitlist.decline_offer` (agent risk: reversible_write, reversible_write, external_commitment, reversible_write) | Optional header = the customer. With it the holder's own authority applies (`holder_contact`; attests first, E5) without `waitlist.subject_override`; Representations do not reach the waitlist; another number → `403 subject_authority_required`. Bodies unchanged: join `{offering_id, subject_party_id, location_id?, preferred_resource_id?, earliest_start?, latest_start?}` → 201; leave `{expected_revision, reason?}`; accept/decline `{expected_revision}` (accept returns the Reservation). |
| E9 | `waitlist_list_mine` | `GET /v1/waitlist/mine` | `waitlist.read_own` (query) | Header required (`400` otherwise). Active entries (≤ 50, oldest first) of the current possessor of the sender's own number: `waitlist_entry_id`, `expected_revision`, `status`, `offering_id`, `offering_key`, `offering_display_name`, `subject_party_id`, `subject_display_name`, `location_id`, `earliest_start`, `latest_start`, `offers[{slot_offer_id, expected_revision, expires_at, start_at, end_at, location_id}]` (only `offered`, unexpired). `no-store`. |
| E10 | `appointments_confirm_attendance` | `POST /v1/appointments/{reservation_id}/attendance` | `appointments.confirm_attendance` (agent risk: low_impact_write) | Body `{response: "accepted"|"declined", expected_revision}` where `expected_revision` is the Reservation revision (read it with `appointments_read` + header). With the header: holder, Representation (`appointments.manage`) or booked-by authority. Result `{reservation_id, reservation_revision, response_status, outcome_status, responded_at, checked_in_at, no_show_at}`. |
| E11 | `communications_summary_read` | `GET /v1/communications/summary?window_start&window_end` | `communications.read_summary` (query, operator) | Window ≤ 92 days (`422` otherwise), timezone required. `{window_start, window_end, purposes[{purpose, total, by_task_status{pending, delivering, completed, cancelled, failed}, by_delivery_status{attempting, accepted, delivered, failed, ambiguous, not_attempted}}]}` counted by scheduled send time; only non-zero keys appear. No contents or recipients. For the owner dashboard (BFF). |

**Reminder and attendance messages.** The `render_context` of `appointment_confirmation`,
`appointment_reminder` (plus `minutes_before`) and `attendance_confirmation_request`
already carries `reservation_id`, `start_at`, `end_at` and `location_id`; it deliberately
does **not** carry the Reservation revision: the context is part of the dedupe identity of
the task, so a revision that changes after an attendance answer would turn the next
reconciliation into a dedupe conflict. `apps/channels` keeps `reservation_id`; the agent
reads the current revision with `appointments_read` (header) right before calling
`appointments_confirm_attendance`, which is also what makes a stale answer fail safely
with the revision conflict instead of overwriting a newer state.

Order of authority inside a Booking command with the header: attest (E5) → holder or
client-to-client Representation → booked-by (existing Reservation, manage scope) →
operator override → Principal Representation.

**Quotes (`request_quote`).** No new engine operation: `requests_submit` on
`/v1/requests/definitions/request_quote/submit` with this input schema (proved by
`tests/e2e/test_request_quote_definition.py`):

```json
{"type": "object", "required": ["lineas"], "additionalProperties": false,
 "properties": {
  "lineas": {"type": "array", "minItems": 1, "maxItems": 100, "items": {
    "type": "object", "required": ["descripcion", "cantidad"], "additionalProperties": false,
    "properties": {
      "offering_key": {"type": "string", "minLength": 1, "maxLength": 160},
      "descripcion": {"type": "string", "minLength": 1, "maxLength": 300},
      "unidad": {"type": "string", "minLength": 1, "maxLength": 40},
      "cantidad": {"type": "number", "exclusiveMinimum": 0},
      "precio_unitario": {"type": "number", "minimum": 0},
      "total_linea": {"type": "number", "minimum": 0}}}},
  "subtotal": {"type": "number", "minimum": 0},
  "impuesto": {"type": "number", "minimum": 0},
  "total": {"type": "number", "minimum": 0},
  "moneda": {"type": "string", "minLength": 3, "maxLength": 3},
  "nota": {"type": "string", "maxLength": 1000}}}
```

Staff create the definition with `request_definition_create` (or the business setup
script). The AGENT needs standing grants `requests.submit` and `requests.read_definitions`
(the definition reads recheck the standing grant) plus `channels.attest_inbound_contact`,
and sends the customer's header (E8); `requests.party_override` is then only needed when
the agent submits for somebody who is not the sender. The agent's `pnpm dev:provision`
does not create the definition nor grant these today (agent repo, not changed here).

## Not in F1 (pending decisions or later phases)

- Possession by one-time code or by a holder reply (case C) and the "verify identity"
  queue: F2/F3. Today possession is `staff_attested` or `channel_attested` (E5).
- Holder-contact authority for `requests_read` / `requests_cancel` (E8 covers submit only).
- A holder granting standing authority from WhatsApp ("sí, y que pueda hacerlo
  siempre"): needs an owner decision, because it is an authority change and AGENT
  actors are banned from `authority_change` operations.
- Holder self-revocation from WhatsApp; revocation is staff-only today.
- Email consent: there is no engine email transport for CommunicationTasks (all
  channels go through the webhook provider), so the consent message is WhatsApp only.
- No date of birth or legal name on Party (doc 38 §7 anti-goal; undecided).
- No sweeper expires pending consent requests; expiry is applied when someone answers
  or a new request is made for the same Reservation, and reads show the stored status.
- Classification and possession changes are audited but do not append
  `party_identity_revisions` entries.
