# Third-party identity and holder authority (F1)

Status: **implemented in the engine** (migrations `0009_party_third_party_authority`,
`0010_third_party_consent`, `0011_holder_secretary_authority`,
`0012_holder_request_authority`, `0013_holder_waitlist_authority`,
`0018_holder_authorization`, `0019_tenant_controller_v12`, `0020_possession_hardening`, `0021_subject_profiles_intake`, `0022_tenant_controller_v13`, `0023_reservation_subject_change`, `0025_tenant_controller_v14`; T0+T1, the security review, T2+T3 and the subject change below). Product direction:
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
   `appointments.read_own`, `parties.lookup` (for `parties_list_mine`),
   `parties.authorize_representative` and `parties.read_own_representations` to the agent's
   authority and policy. Since T0 (owner decision 2026-11-10) the patient agent does **not**
   hold `appointments.subject_override` (all are delegable from owner policy v12), nor, since
   the 2026-11-11 review, `parties.read_relationships` (staff-only) or
   `parties.add_contact_point` (unused).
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
client-to-client Representation → listed contact (book only, T0) → booked-by (existing
Reservation, manage scope, only while the patient holds no own verified number, T1) →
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

## T0+T1: changes asked by another person (owner decisions 2026-11-10)

Product design: `request-engine-app/docs/planes/datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`
§3. The authority over an appointment is the patient's (the subject). Guarantees amended:
`INV-PARTY-REPRESENTATION-001`, `INV-RESERVATION-BOOKED-BY-001`, `INV-HOLDER-RESERVATIONS-001`,
`INV-THIRD-PARTY-CONSENT-001`. Proof: `tests/e2e/test_holder_authorization_http.py`.

* **Listed contact (book only).** With the header, `appointments_book` is allowed for a
  subject Party whose own record lists the sender's number as an active contact point
  (any role, also `belongs_to_party_id`), audited `listed_contact` (`contact_point_id` of
  the subject's row, `acting_party_id` = the number's current possessor or null). This is
  how «para mi hija Ana» works without the override: the agent registers Ana with the
  sender's number and books. A number with a lapsed channel possession (recycled) books
  for nobody. It never manages.
* **Booked-by narrowed.** E6 manage authority (and the E1/E2 visibility it gives) applies
  only while the patient holds no current possession-verified number of their own
  (`request_engine.party_holds_own_contact`). An adult son or a teenager 13–17 with their
  own WhatsApp decides: whoever booked asks with E3 and the patient answers in their chat.
* **Holder authorization from the holder's own number.**
  `parties_representation_grant_by_holder` — `POST /v1/parties/representations/by-holder-contact`,
  capability `parties.authorize_representative` (agent risk `reversible_write`), header =
  the holder (`400` without it), body `{representative_contact: "whatsapp:+E164",
  representative_display_name, scopes: [appointments.book|appointments.manage] (1..2),
  valid_days 1..90 (90)}`. The holder is the current possessor of the header number (the
  command first attests it, E5), else `403 holder_contact_required`. The representative is
  the current possessor of the named number, else the single active Party listing it as its
  own, else a new person registered with it (`representative_created`); several listing it
  and none holding it → `409 representative_ambiguous`; the holder's own number → `422`.
  One row per scope: `authorized_contact`, `grant_source = holder_channel`, `valid_until =
  now + valid_days` (DB CHECK ≤ 90 days; staff cannot submit `holder_channel`). Same active
  scope → `409 party_representation_exists`. `201 {representative_party_id,
  representative_created, representations[]}`.
  `parties_representations_list_mine` — `GET /v1/parties/representations/mine`
  (`parties.read_own_representations`, header): current rows of the sender's Party,
  `direction` `granted` (people it authorized, or a registered guardian) or `received`.
  `parties_representation_revoke_by_holder` — `POST
  /v1/parties/representations/{id}/revoke-by-holder-contact` (`parties.authorize_representative`,
  header, body `{reason?}`): only the represented holder's own `authorized_contact` rows,
  otherwise opaque `404 party_representation_not_found`.
* **Guardian of a minor (staff).** `parties_representation_grant` takes `minor_birth_date`
  instead of `valid_until` (exactly one): only `authority_kind = guardian` with
  `grant_source = staff_verified_document`, only for a minor today; `valid_until` = the 18th
  birthday at 00:00 UTC (Feb 29 → Feb 28). The date is not stored on the Party.
  `parties_relationships_list` now also returns `representative_display_name` /
  `represented_display_name` and `party_display_name` / `related_party_display_name`.
* **Requests expire and go to staff.** A consent request expires at
  `min(now + expires_in_minutes, appointment start)`; none is created for an appointment
  starting within a minute (`409 appointment_not_changeable`, reason `appointment_starting`).
  `third_party_consent_list_unanswered` — `GET /v1/third-party-consent-requests/unanswered?limit`
  (`requests.list_unanswered_third_party_consent`, HUMAN staff only, AGENT → `403
  consent_staff_only`): expired (stored, or pending past `expires_at`; there is no sweeper)
  and not yet reviewed requests of the last 30 days, most urgent appointment first, with
  `requester_display_name`, `requester_contact`, `holder_party_id`, `holder_display_name`,
  `appointment {reservation_id, start_at, status, offering_display_name}`, `desired`,
  `proposed_start_at`, `expires_at`, `created_at`, `revision`.
  `third_party_consent_staff_review` — `POST /v1/third-party-consent-requests/{id}/staff-review`
  (`requests.review_third_party_consent`, HUMAN only, Idempotency-Key, body
  `{expected_revision, note 1..500}`): expires a due pending row first, records the review
  once (DB guard: expired → expired only), outbox `third_party_consent.staff_reviewed.v1`.
  Errors `409 revision_conflict`, `409 consent_request_not_expired` (`still_pending`,
  `already_reviewed`, or another status), `404 consent_target_not_found`. Staff change the
  appointment with the normal panel commands. The requester is never told whether a
  request existed (E3 stays `202`); the agent tells them a neutral text and hands off.

## Security review of T0+T1 (migration `0020_possession_hardening`, 2026-11-11)

An independent review found that the «own number» attestation could be won by the wrong
person. Fixes (proof: `tests/e2e/test_contact_possession_hardening_http.py`):

* **Number saved for somebody else.** `party_contact_points.listed_for_another` (body field
  of `parties_register` contact points and of `parties_add_contact_point`) marks a number
  saved on a Party only to reach it: it belongs to the person who wrote, or to a parent. Such
  a row is never an E5 candidate and can never carry possession (CHECK); `listed_contact`
  (book only) still matches it. With `X-RE-Inbound-Contact`, registering the sender's own
  number **requires** the field (`true` = the Party is somebody else, «para mi hija Ana»;
  `false` = the sender), else `422 party_registry_input_invalid`. Before this, an
  unregistered mother booking for her daughter became the possessor of the daughter's
  record (holder authority over her). When the mother registers herself, her own row is the
  single eligible candidate and becomes the possessor. Staff verifying possession of a row
  clears the mark.
* **Withdrawal blocks the number.** `parties_withdraw_contact_possession` now sets
  `possession_blocked_at`: while an active row of the value carries it and nobody possesses
  the value, attestation records nothing and the value books for nobody
  (`request_engine.contact_value_untrusted`, also used by `listed_contact`), until staff
  verify a row. Before, withdrawal erased the lapsed marker and the next writer of a recycled
  number got possession.
* **Parties of the sender.** `parties_list_mine` — `GET /v1/parties/mine?name=` (capability
  `parties.lookup`, header required, read only, `no-store`): `[]` for an untrusted value;
  `holder` (current possessor, name shown); `attestable` (the single record the next attested
  command would make the possessor, **name withheld**: a number reception mistyped must not
  reveal a stranger); `listed` (another record listing the number, only when `name` fits;
  book only). `name_matches` tells whether a record fits the given name. The assistant uses
  it instead of `parties_lookup` by the sender's number.
* **Rename by the sender.** `parties_rename` with the header attests first and then renames
  only the Party that currently holds the sender's number (`403 holder_contact_required`).
* **Holder authorizations reveal nothing.** The holder's list shows the name the holder gave
  (`party_representations.representative_given_name`), never the clinic's record of that
  number; the grant response no longer carries `representative_created`; a number several
  Parties list and nobody holds is treated like an unknown number (new person, `201`), so
  `409 representative_ambiguous` no longer exists. `valid_from` and `valid_until` come from
  one instant (the 90-day CHECK used to fail by microseconds), and an expired authorization
  of the same pair and scope is closed (revoked, reason recorded) before a new one.
* **Relationships list is staff-only.** `parties_relationships_list` refuses an AGENT
  (`403 party_authority_staff_only`), as documented in the staff table above; the assistant
  never used it and no longer requests `parties.read_relationships`.

Residual risk (owner decision pending): a number reception registers **without** marking it
«número de otra persona» (a child with the parent's number, or a mistyped number) still
becomes possessed by whoever first writes from it with an attested command. The assistant
mitigates it (it never books «para» somebody on an `attestable` record and only uses an
`attestable` record for the sender when the name the sender gives fits), and reception can
mark the number at registration; the full fix is possession by one-time code (F2).

## T2+T3: patient data between clinics and the one-time intake link (2026-11-11)

Product design: `request-engine-app/docs/planes/datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`
§0, §2, §7.1, §7.2. Legal reason (⚖️ to be confirmed by a Dominican lawyer): Ley 172-13
requires consent before giving data to another controller and knowing that someone is a
patient of clinic X is health data; WhatsApp Business policy forbids collecting full ID
numbers in chat. Proofs: `tests/e2e/test_subject_platform_profile_http.py`,
`tests/e2e/test_party_intake_links_http.py`. Capabilities (owner policy v13, migration
`0022_tenant_controller_v13`, **not adopted by any existing business yet**):
`identity_exchange.subject_lookup`, `identity_exchange.subject_consent`,
`parties.issue_intake_link`.

### T2 — the patient's platform profile (S0d proof `subject_channel_consent`)

S0d (`docs/v3/42-s0d-federated-party-identity-adoption.md`) is reused, not duplicated: the
profile is a `portable_party_identities` row whose alias is the patient's own WhatsApp
number (`portable_party_identifiers` kind `whatsapp`, authority `channel`, HMAC fingerprint
`identity-exchange:v1|channel|whatsapp|<E.164>` with the S0d key; never the raw number), and
each clinic's local link is `organization_party_bindings` with the new proof
`subject_channel_consent` next to `operator_document_witness`. The profile row
(`portable_party_subject_profiles`) holds only the consented display name and timestamps:
no phone (the destination takes the number from the attested sender), no birth date (Party
has none), nothing clinical and **no clinic**. The S0d operator functions keep refusing the
channel alias. Only a channel adapter (AGENT/INTEGRATION principal with
`channels.attest_inbound_contact`) asserts the proof; a HUMAN gets
`403 identity_exchange_channel_adapter_required`. Every call needs
`X-RE-Inbound-Contact: whatsapp:<E.164>` (`400` without it).

| operationId | Method and path | Capability | Contract |
| --- | --- | --- | --- |
| `identity_exchange_subject_profile_status` | `GET /v1/identity-exchange/subject-profile` | `identity_exchange.subject_lookup` | `{reuse_available, save_available}`, `no-store`, read only. `reuse_available`: a fresh profile (not revoked, re-attested within 180 days) exists for the sender, this business is not bound to it and **no active Party here lists the number** (a first-time sender). `save_available`: the sender currently holds an own number here and no fresh profile exists. A lapsed/withdrawn number answers both false. |
| `identity_exchange_subject_profile_save` | `POST /v1/identity-exchange/subject-profile` | `identity_exchange.subject_consent` | Body `{consent_text 1..2000, consent_message_id? 1..200, consented_at?}`, Idempotency-Key. Attests (E5); the sender must hold an own number here (`403 holder_contact_required`). Creates or refreshes the profile from that Party's display name (an S0d identity the Party is already bound to gains the alias; joining two identities → `409 identity_exchange_identity_conflict`). `201 {"status":"saved"}`. |
| `identity_exchange_subject_profile_adopt` | `POST /v1/identity-exchange/subject-profile/adoptions` | `identity_exchange.subject_consent` | Same body. For a first-time sender with a reusable profile: registers a **new** local Party with the profile's name and the sender's number as its own (then channel-attested), binds it with `subject_channel_consent`, consented fields `display_name, phone`; insurance and every other local identifier stay at the other clinic. `201 {party_id, display_name, consented_fields}`. **Every** reason it cannot happen (no profile, revoked, stale, already reused or registered here, a concurrent winner) is the same `409 platform_profile_unavailable` with the same message. |
| `identity_exchange_subject_profile_revoke` | `POST /v1/identity-exchange/subject-profile/revocations` | `identity_exchange.subject_consent` | Same body. Clears the name and marks the profile revoked: no future reuse anywhere. Always `200 {"status":"accepted"}`, whether or not a profile existed. Already reused local Parties stay (each clinic's own record with the consent of its time). |

Each consent is an immutable tenant fact of the clinic where it was given
(`subject_identity_consents`: kind `profile_save` / `profile_reuse` / `profile_revoke`,
`consent_text` (exact text shown), `consent_message_id`, `consented_at`, the number,
the local Party, the recording principal; SELECT/INSERT only for the runtime). Audit
details carry the proof, the consented fields and the message id, never the other clinic.
Silence: responses never name another clinic or the profile's contents before the «sí»;
the agent never says it «found» the person.

### T3 — one-time intake link for cédula and insurance

| operationId | Method and path | Capability | Contract |
| --- | --- | --- | --- |
| `parties_intake_link_issue` | `POST /v1/party-intake-links` | `parties.issue_intake_link` | Header = the sender (required). Body `{fields: ["cedula"|"insurance"] 1..2, expires_in_minutes 15..4320 (1440), reservation_id? (an appointment of the sender's Party)}`, Idempotency-Key. Attests; the sender must hold an own number (`403 holder_contact_required`). Supersedes the Party's open link, stores only the SHA-256 of a 256-bit secret. `201 {intake_link_id, token, expires_at, fields}`; `token` = `<organization uuid hex>.<secret>`, returned **once** (a replay answers `token: null`: issue a new link). `no-store`. |
| `parties_intake_links_list` | `GET /v1/parties/{party_id}/intake-links` | `parties.lookup` | The Party's last 20 links: `status` (`open`, `submitted`, `superseded`, `locked`, `expired`), `outcome` (`stored` / `needs_review`), `submitted_fields` (`cedula`, `insurance`, `no_insurance`), `review_reasons` (`cedula_differs`, `cedula_in_use`, `insurance_in_use`). Never values: staff read them with the ordinary Party reads (identity documents, administrative identifiers). |
| `party_intake_link_read` | `POST /v1/party-intake-links:read` | — (token) | Public, no principal (`x-request-engine-authentication: intake-link-token`). Body `{token}`. `{business_display_name, fields, expires_at}`. Unknown, expired, used, superseded, locked or malformed → the same `404 intake_link_invalid`. |
| `party_intake_link_submit` | `POST /v1/party-intake-links:submit` | — (token) | Body `{token, cedula?, insurance_issuer?, insurance_member_id?, without_insurance?}` (only requested fields). A malformed value → `422 intake_value_invalid` with `details.field` only (never the value) and counts against the link (10 lock it). Writes the cédula (`party_identity_documents`, full 11 digits, as the engine stores documents locally; the S0d global index stays a keyed fingerprint) and the insurance (`party_administrative_identifiers` `insurance_member`) on the issuing business's Party, `source_kind = subject`, `platform = intake_link`, audited under the issuer. A value another record of the business has, or a different cédula already on the Party, is **not written**: the link records `needs_review` and the answer is the same `200 {"status":"received"}`. Single use. |

The token is a capability for exactly one write of the requested fields on that Party
before it expires; it carries the organization id so the form resolves the tenant without
any cross-tenant read; it never travels in an engine URL (body only). The public app page
keeps it in the URL fragment (`/datos#<token>`), so it never reaches a server log or a
`Referer`. Rate limiting: per link (10 rejected submissions) in the engine and per client
address in the app BFF.

### Patient data typed or photographed in chat (owner decision 2026-11-24)

The intake link is now optional: the assistant records what the patient types, dictates
or photographs, forwarding the sender in `X-RE-Inbound-Contact` (guarantee
INV-PATIENT-DATA-BY-CHAT-001). Without the header each operation keeps its operator
behaviour (staff, or the agent under a staff delegation).

| operationId | Method and path | Capability (agent risk) | With the header |
| --- | --- | --- | --- |
| `parties_add_document` | `POST /v1/parties/{party_id}/documents` | `parties.add_document` (`reversible_write`) | Body `{kind: "cedula", value}` (separators allowed; authority defaults to `DO:JCE`), Idempotency-Key. `201` document view plus `warnings` (`["cedula_check_digit_mismatch"]` when the JCE check digit fails: stored anyway, confirm with the person). |
| `parties_add_administrative_identifier` | `POST /v1/parties/{party_id}/administrative-identifiers` | `parties.add_administrative_identifier` (`reversible_write`) | Body `{kind: "insurance_member", issuer, value}` (issuer = aseguradora, value = afiliado; both normalized), Idempotency-Key. `201` identifier view. |
| `appointments_note_add` | `POST /v1/appointments/{reservation_id}/notes` | `appointments.annotate` (`low_impact_write`) | Body `{body}`. The sender must be the subject (own number), its `appointments.manage` Representative or the number that booked it (E6), else `403 party_authority_required`. |

Who may write a document or an identifier on `party_id`: the Party that currently
possesses the sender's number, a Party the sender's own Party represents (active, current
`appointments.book` or `appointments.manage` Representation: staff-registered guardian or
holder-authorized contact), or a Party whose own record lists the sender's number while it
holds no number of its own («para mi hija Ana»). Otherwise `403 holder_contact_required`.
The fact is recorded `source_kind = subject`, `platform = chat`, with the sender evidence in
the audit. The same value again returns the stored row (`201`, no new revision); another
value of the same kind/issuer is `409` with `details.conflict = party_has_other_document` /
`party_has_other_identifier`; a value another record holds is `409` with
`details.conflict = value_held_by_other_party` and no Party id or name. Codes:
`party_document_conflict`, `party_administrative_identifier_conflict`. A missing
`channels.attest_inbound_contact` permission is `403 capability_required`; a malformed
header is `400 inbound_contact_invalid`.

## «Esta cita es de otra persona»: changing the subject (2026-11-11)

Migration `0023_reservation_subject_change`, operation `appointments_change_subject`
(`POST /v1/appointments/{reservation_id}/change-subject`, capability
`appointments.change_subject`, policy v14). HUMAN staff only: an AGENT on its own
authority gets `403 human_staff_required` even if granted, so the patient assistant can
never re-assign whose appointment it is. Since migration `0035` the business agent may do
it only under a staff member's delegation (`X-RE-Delegation-ID`) when that person holds
the capability; see `staff-delegation-via-agent.md`. Guarantee `INV-RESERVATION-SUBJECT-CHANGE-001`.

What the change means for the authority rules above:

* **Authority follows the subject, from the moment of the change.** Every rule is
  evaluated against the *current* `subject_party_id` inside the command transaction, so
  nothing is copied: the old patient's number stops being `holder_contact` for the
  appointment, the new patient's own possessed number becomes it, and a client-to-client
  Representation of the old patient no longer reaches the appointment (one of the new
  patient does).
* **`booked_by` is provenance and is never rewritten.** Whoever booked from their number
  keeps the E6 rule exactly as written: they manage the appointment only while the
  *new* subject has no own possession-verified number
  (`request_engine.party_holds_own_contact`). Example: Pedro books under his own name for
  his wife Ana; staff move it to Ana; Ana holds her own number, so Pedro can only *ask*
  (third-party consent to Ana), as any third party. If the new subject is a child
  registered with the booker's number, the booker keeps managing it (E6).
* **`listed_contact` is unchanged**: it only ever authorizes *booking*, so it plays no
  role after the fact.
* **Pending third-party consent requests** about the appointment are not rewritten: if
  the old holder answers «sí», execution re-checks authority against the current subject
  and is refused (403); staff see it in the unanswered list as usual.
* **Attendance and reminders belong to the person**: the old patient's «sí, voy» stops
  counting (only responses after `subject_changed_at` are current; history is kept),
  their customer arrival estimate is superseded, pending reminders addressed to them are
  withdrawn and the worker re-plans them for the new patient
  (`reservation.subject_changed.v1`). The app clears the chat ↔ appointment link
  (`apps/channels`), which the engine does not own.
* Time, Resources, service, Location, commercial commitment and booked-by stay; the
  change is reversible (staff can move it back, another audited change).

Changing the **service** while moving an appointment is not offered:
`appointments_reschedule` keeps the Reservation's `offering_version_id` because the
commercial commitment (amount, currency, planned duration) and the claim set are those
of that service version (`_require_preserved_commercial_commitment`); a different
service is a different commitment, so it is a cancel + book (or a future explicit
«change service» command with its own price/commitment semantics), not a reschedule.

## Not in F1 (pending decisions or later phases)

- Possession by one-time code or by a holder reply (case C) and the "verify identity"
  queue: F2/F3. Today possession is `staff_attested` or `channel_attested` (E5).
- Holder-contact authority for `requests_read` / `requests_cancel` (E8 covers submit only).
- Standing authority beyond 90 days from WhatsApp, and a representative revoking
  themselves (T1 covers the holder's grant of at most 90 days and the holder's revocation).
- Email consent: there is no engine email transport for CommunicationTasks (all
  channels go through the webhook provider), so the consent message is WhatsApp only.
- No date of birth or legal name on Party (doc 38 §7 anti-goal; undecided).
- No sweeper expires pending consent requests; expiry is applied when someone answers,
  a new request is made for the same Reservation or staff review it, and the staff list
  treats overdue pending rows as expired. No outbox fact is emitted at the expiry moment.
- Classification and possession changes are audited but do not append
  `party_identity_revisions` entries.
