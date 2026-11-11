# F7g Queue Order Facts — Placement, Priority Kinds, Visitor Spacing and Step-Out

Status: **implemented on 2026-11-11** (migrations `0031_queue_order_facts`,
`0032_tenant_controller_v16`, `0033_queue_entry_returns` and
`0034_tenant_controller_v17`). Owner: Queue. Extends `43-same-day-triage.md` (F7e) and
`docs/architecture/queue-turns.md` (design `fila`).

## 1. Why

A Dominican doctor's office sees patients by arrival plus appointments, emergencies, the
legal priority of personas envejecientes (Ley 352-98), embarazadas and personas con
discapacidad (Ley 5-13), and medical sales reps («visitadores médicos») between
patients. The owner wants the front desk to move a turn up/down or to a position, set a
priority, and the patient to step out from WhatsApp and keep their place.

F7e said «no mutable positions, no generic priority values». F7g keeps that spirit:
**closed kinds, append-only ordered facts, audited, idempotent and revision-fenced**,
and **with no fact the order is exactly the F7e/Q1 order**. Nothing rewrites
`admitted_at`, numbers or any other entry column; the order is *derived*.

## 2. Facts (migration 0031)

| table | row | rule |
|---|---|---|
| `queue_entry_placements` | entry, `before_queue_entry_id` (NULL = at the end), creator principal, `reason` (≤ 250), `created_at` | latest per entry wins; anchor ≠ entry (CHECK) |
| `queue_entry_priorities` | entry, `priority` ∈ `none`, `urgent`, `preferential`, `visitor`, creator principal, `reason` (≤ 250), `created_at` | latest per entry wins |

Both: tenant FKs to `queue_entries` / `principals`, FORCE RLS, `SELECT, INSERT` only for
the runtime role and an immutability trigger (`reject_queue_order_fact_mutation`).
`service_queue_policies.visitor_every_n_patients` (0..20, default 3) is a new policy key.

## 3. The derived order (`queue/domain/turn_ordering.py`, read by `turn_order.py`)

1. **Base** (unchanged): with `appointment_first`, present patients whose appointment
   hour came, by start; then everybody by admission/number (`lose_place` re-times a
   passed remote turn by its arrival).
2. **Tiers** — only when a priority fact exists: urgent (by when the priority was set);
   then, in base order, the appointment tier, preferential, everybody else. A preferential
   patient whose appointment is due stays in the appointment tier.
3. **Visitors** are interleaved, not tiered. `n = visitor_every_n_patients`;
   `c` = non-visitor calls of the day since the last visitor call. The next visitor sits
   after the next `max(n − c − u, 0)` *callable* patients (present and not held; a remote
   or held patient keeps its place but is not counted as seen), where `u` is the number
   of callable urgent turns (urgent turns always precede visitors and, being called
   first, count as seen — so the order shown is the order the calls follow); following
   visitors every `n` callable patients. `n = 0`: every visitor after every patient.
4. **Placements** apply last («the desk always wins»), in creation order, the latest per
   entry: the entry is removed and inserted just before its anchor when the anchor is
   still waiting today; at the end when the anchor is NULL. **Degradation**: when the
   anchor left the waiting line (called, gone, closed day) the placement does nothing and
   the entry keeps the position steps 1-3 give it. A priority fact newer than an entry's
   latest placement supersedes that placement (the latest desk action on the entry wins).
   «Al final» means last among the waiting — also behind later arrivals — until the desk
   moves the turn again or it is called.

`call_next` takes the first present, unheld, unskipped entry of that order (and stamps
remote turns it passed, as before). «Ahead», the staff read's `order_position`,
`queue.status`, the client ticket, live capacity and the estimator use the same order.

## 4. HTTP contract

All commands: `Idempotency-Key` header (1..250) required; replay with the same key and
body returns the stored answer; `expected_revision` is the entry's revision (the staff
read's `queue_revision`, the ticket's `expected_revision`). Every command bumps the
entry revision, writes an audit record (`queue.place` / `queue.set_priority`) and an
outbox event (`queue.entry_placed.v1` / `queue.entry_priority_set.v1`, identifiers and
closed values only) that re-evaluates turn notices.

### 4.1 `queue_entry_place` — POST `/v1/queue-entries/{queue_entry_id}/place`

Capability `queue.place` (operator, `reversible_write`). Body:

```json
{"before_queue_entry_id": "uuid | null", "expected_revision": 3, "reason": "string|null (1..250)"}
```

`null` = al final. «Subir uno / bajar uno / poner en posición N» are UI conveniences:
sort the staff read by `order_position` and send the entry that should end up right
after the moved turn (or `null` for last).

### 4.2 `queue_entry_set_priority` — POST `/v1/queue-entries/{queue_entry_id}/priority`

Capability `queue.set_priority` (operator, `reversible_write`). Body:

```json
{"priority": "none|urgent|preferential|visitor", "expected_revision": 3, "reason": "string|null (1..250)"}
```

`check-in` (`queue_check_in`, POST `/v1/queues/{id}/check-in`) and `queue_join` accept
optional `priority` and `priority_reason` (same values); the caller then also needs
`queue.set_priority`. Omitted = no fact.

### 4.3 Response of both (`QueueOrderResultView`, 200)

```json
{"queue_entry_id": "uuid", "queue_id": "uuid", "status": "waiting", "revision": 4,
 "action": "place|set_priority", "priority": "none|urgent|preferential|visitor",
 "priority_reason": "string|null", "position": 2, "before_queue_entry_id": "uuid|null",
 "reason": "string|null", "recorded_at": "timestamp"}
```

`position` is the 1-based calling position among today's waiting turns after the command.

### 4.4 Errors

| code | status | when |
|---|---|---|
| `queue_entry_not_found` | 404 | unknown entry (or another tenant's) |
| `queue_entry_not_waiting` | 409 | the entry is not `waiting` (details `status`) |
| `revision_conflict` | 409 | `expected_revision` stale |
| `queue_anchor_invalid` | 422 | details `reason`: `self`, `not_found`, `other_queue`, `other_day`, `not_waiting` |
| `queue_inactive` / `queue_not_found` | 409 / 404 | the queue |
| `capability_required` | 403 | missing `queue.place` / `queue.set_priority` |

### 4.5 Staff read additions (`queue_staff_read`, GET `/v1/queues/{id}/staff`)

`priority` (default `none`), `priority_reason`, `order_position` (waiting turns of today;
`null` otherwise). Rows are still listed by admission; sort by `order_position`.

### 4.6 Policy (`queue_service_policy_read` / `_update`)

`visitor_every_n_patients` (0..20). Optional on PUT (omitted = 3).

### 4.7 `queue_entry_return_to_waiting` — POST `/v1/queue-entries/{queue_entry_id}/return-to-waiting`

Added after the live test as the secretary (2026-11-11): once a turn was called the
desk's only exit was «No se presentó» (terminal), but the called patient is often in the
bathroom or outside. Capability `queue.return_to_waiting` (operator; unclassified for
agents like `queue.call_next`, owner decision pending). It is its own capability, not a
facet of `queue.call_next`: call-next is a server-selected advance without a revision
fence, this reverses one specific call with a revision fence and a placement choice; the
engine keys capabilities per semantic command (as `queue.skip`, `queue.operator_select`).
v16 is immutable and already adopted, hence `tenant-controller-v17` (§7). Body:

```json
{"expected_revision": 5, "placement": "keep_place|next|end", "reason": "string|null (1..250)"}
```

* `called -> waiting` (only `called`; `serving` and terminal states are refused). The
  call is retracted forward: a `queue_entry_returns` fact keeps the retracted
  `called_at` (one per call), the entry's `called_at` is cleared, the revision bumps,
  audit `queue.return_to_waiting` and outbox `queue.entry_returned.v1` (queue_id,
  placement, position, ticket_number, retracted_called_at, revision). The database guard
  admits `called -> waiting` only with `called_at` cleared and that fact present.
* `keep_place`: no new fact; the turn's derived place (admission order and its existing
  desk facts). `next`: a placement before today's current head (the first waiting turn
  in the derived order; nothing when nobody waits); `end`: a placement at the end. Both
  use `queue_entry_placements` (same degradation rules, §3).
* Presence is unchanged: a remote turn stays remote (`arrived_at` untouched) and keeps
  `passed_while_remote_at`.
* The retracted call no longer counts: «van por el …» (`now_serving_number`), the visitor
  spacing and the pace observations use `called_at`, which is cleared.
* Notices: while waiting again nothing says «le están llamando». When the turn is called
  again `queue_called` is told again, once for that call (dedupe token `call-{returns + 1}`;
  a turn never returned keeps the original key). A `queue_called` already handed to
  Communications before the return (within its ~30 s dispatch spread) may still be
  delivered; it is not recalled.
* Response: `QueueOrderResultView` with `action = "return_to_waiting"`, `placement`,
  `position`, `before_queue_entry_id` (the head for `next`), `revision`.
* Errors: `queue_entry_not_called` 409 (details `status`), `revision_conflict` 409,
  `queue_entry_not_found` 404, `capability_required` 403.

## 5. The patient steps out (holder mode)

`queue_recall_hold` (POST `/v1/queue-entries/{id}/recall-hold`) and
`queue_release_recall_hold` (POST `/v1/queue-entries/{id}/recall-hold/release`) accept
`X-RE-Inbound-Contact`. With it (caller needs `channels.attest_inbound_contact`):

* the entry must be the waiting turn of the Party that currently possesses the sender's
  own number (holder authority; `lock_inbound_contact_party_authority` accepts scopes
  `queue.recall_hold` and `queue.release_recall_hold` since 0031). Another person's turn
  → 403 `party_authority_required`. No Representation and no operator override apply;
* hold kinds: `until_customer_initiates`, or `until_time` with `until_at` at most 180
  minutes ahead; `until_event` or a longer `until_time` → 422
  `holder_recall_hold_not_allowed` (details `reason`: `kind_not_allowed`,
  `until_at_too_far`). The holder can release only such holds (an `until_event` hold
  belongs to staff → 422 `holder_recall_hold_not_allowed`);
* the audit record carries `subject_authority.mode = holder_contact`.

Without the header both stay operator commands (F7e). `queue.recall_hold` and
`queue.release_recall_hold` are now classified `low_impact_write`, so an AGENT principal
whose owner granted them can execute them (also without the header: staff parity).

The client ticket (`queue_ticket_status`, `queue_tickets_list_mine`) exposes `on_hold`,
`recall_hold_id`, `hold_kind`, `hold_until_at` and `expected_revision`, so the assistant
releases with `{"hold_id": recall_hold_id, "expected_revision": expected_revision}`.
While held the turn keeps its place (F7e): it is not called and does not count in
others' «ahead»; on release it is back where it was.

## 6. Notice `queue_hold_return`

Template key `queue_hold_return` (version 1), purpose accepted by
`organization_channel_policies` since 0031, WhatsApp only unless the owner configured
the purpose. Due when a turn held with `until_customer_initiates` or `until_time` would
be within `approaching_ahead_present` of the head if released, and a call moved the line
after the hold or 5 minutes passed since it. Once per hold (dedupe key
`queue-entry:{entry}:queue_hold_return:{hold_id}:v1`); not counted against
`max_auto_notices_per_ticket`; expires 90 minutes after creation. Suggested text: «Ya
casi te toca; cuando vuelvas escríbeme "ya volví"».

`render_context` = the common turn context (`queue_id`, `queue_display_name`,
`location_name`, `timezone`, `service_date`, `now_serving_number`, `queue_entry_id`,
`ticket_number`, `present`, `ahead_total`, `ahead_on_site`) plus `recall_hold_id`,
`hold_kind`, `hold_until_at` (ISO or null) and `return_phrase` (`"ya volví"`).

While a turn is held it gets no `queue_turn_next`, `queue_turn_approaching` or
`queue_turn_window_changed`; `queue_called`, `queue_doctor_delayed` and
`queue_day_cancelled` are unchanged.

## 7. Authority (migration 0032)

`tenant-controller-v16` = v15 + `queue.place` + `queue.set_priority` (delegable,
operational). The step-out grants were already in the manifest since v9.
`tenant-controller-v17` (migration 0034) = v16 + `queue.return_to_waiting`. New
organizations select v17; existing roots move only through dual-consent adoption
(v1-v16 → v17). No migration adopts an organization.

## 8. Serialization

Lock order shared with `call_next` and F7e: entry → its queue id; lock the ServiceQueue
row; close past days; lock the entry (`FOR UPDATE`, revision, `waiting`); lock the anchor
`FOR SHARE` and validate it; holder authority (possession attest, contact `FOR SHARE`);
write the fact; bump revision; audit/outbox/idempotency. A concurrent `call_next` either
sees the whole placement or none of it; a placement whose anchor was just called fails
`queue_anchor_invalid` (`not_waiting`) and writes nothing.

## 9. Evidence

`tests/modules/queue/test_turn_ordering.py` (pure order: no facts, tiers, visitor
spacing n=3/n=0/with calls, remote and held, placements and degradation),
`tests/e2e/test_queue_order_facts_http.py` (HTTP on PostgreSQL 18: number order without
facts, placement/at end/latest wins/anchor gone/errors/replay, urgent → preferential →
regular with the visitor after 3, n=0, holder hold/release only own turn and kinds,
`queue_hold_return` once per hold) and
`tests/integration/v3_first_vertical/test_queue_order_race.py` (place vs `call_next` on
the real queue lock). Return to waiting: keep_place / end / next, replay, errors,
the guard backstop, the call notice told again only for a new call and a remote turn
staying remote (`test_queue_order_facts_http.py`).

## 10. Not done / limits

* Turns for another person (holder only, as in Q1).
* The visitor spacing counts calls, not consultation time.
* «Al final» is absolute (also behind later arrivals) until moved again.
* Priority is not shown to the client (the ticket shows no priority).
