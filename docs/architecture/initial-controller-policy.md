# Native initial controller policy

> **Current scope (2026-10-24):** this document governs **tenant** initial-controller
> policy only. It does not define the new platform-owner policy from ADR 0014.
> Current application code selects `tenant-controller-v21` for new organizations
> (Alembic migration `0061_tenant_controller_v21`: v20 plus the delegable waiting-room
> screen read `queue.display_read`, see "v21 waiting-room screen read (migration 0061)"
> below). Existing roots reach v21 only through dual-consent adoption (apply accepts
> v1-v20→v21). v20 (migration `0054_tenant_controller_v20`) is v19 plus the four
> complete-queue grants. v19 (migration
> `0042_tenant_controller_v19`) is v18 plus the four `communications.preferences_*`
> grants. v18 (migration `0037_tenant_controller_v18`) is v17 plus the five
> `receivables.*` grants. v17 (migration
> `0034_tenant_controller_v17`) is v16 plus `queue.return_to_waiting`. v16 (migration
> `0032_tenant_controller_v16`) is v15 plus 2 delegable Queue capabilities. v15 (migration
> `0027_tenant_controller_v15`) is v14 plus 6 delegable Queue capabilities. v14 (migration
> `0025_tenant_controller_v14`) is v13 plus 4 delegable Booking capabilities. v13 (migration `0022_tenant_controller_v13`) is v12 plus 3 delegable
> T2/T3 capabilities (owner decisions 2026-11-10). v12 (migration `0019_tenant_controller_v12`) is
> v11 plus 6 delegable third-party authority capabilities. v11 (migration `0017_tenant_controller_v11`)
> is v10 plus 44 delegable routine-staff capabilities (section below). v10 (migration `0003_tenant_controller_v10`)
> is v9 plus delegable operational `appointments.annotate`.
> v9 (provenance migration `0044_tenant_controller_v9`) is v8 plus fifteen
> delegable operational front-desk capabilities; v8 (provenance migration
> `0043_staff_invitation_proposals`) is v7 plus delegable operational
> `staff.propose_invitation`, ADR 0019. Existing roots reach v10 only through
> dual-consent adoption; apply accepts v1-v5→v6, v1-v6→v7, v1-v7→v8, v1-v8→v9
> (already recorded consent only) and v1-v9→v10.
> Immutable v1–v9 remain historical authority manifests, not rewritten defaults.

Schema authority: the immutable v1–v9 manifests are seed rows of the accepted
`0001_initial` baseline (2026-10-23 rebaseline, `docs/audits/postgresql-rebaseline-0047.md`);
v10 is appended by the current Alembic migration `0003_tenant_controller_v10`.
Revision labels below (0021, 0039, 0040, 0043, 0044 and the older
0036/0037/0038/0053) are provenance from collapsed migration chains, not current
Alembic revisions or current release certification. Exact-head CI remains
authoritative.
Owner: Tenancy. Scope: new native organizations created by the private owner command.
This does not define a core administrator role or make platform authority tenant authority.

## Existing controller adoption (bounded, opt-in)

The accepted [ADR 0016](../adr/0016-existing-controller-policy-adoption.md)
adds a separate dual-consent journey for organizations whose immutable initial
policy is v1 through v6. The original active HUMAN root requests adoption through
`POST /v1/controller-policy-adoptions`; a current HUMAN platform operator with
the dedicated `platform.organization.adopt_initial_controller_policy` grant may
apply only that durable, unexpired consent through
`POST /v1/platform/controller-policy-adoptions/{request_id}:apply`. The root can
withdraw consent and inspect only its own request. A separately authorized
platform reader can list bounded pending requests, exposing only organization,
controller and policy/revision metadata needed to complete the handoff.

The command adds only missing tenant grants from the approved v1-v6 to v7 delta. Previously committed pending v1-v5 to v6
consent remains target-bound and can still be applied to v6; migration never
retargets consent.
It never backfills existing roots, restores a revoked grant, rewrites the original
root fact, grants platform authority to a tenant, or turns a platform operator
into tenant staff. Root consent requires the immutable root relationship, current
active binding and recent phishing-resistant HUMAN authentication. Application
requires the dedicated platform capability, current platform authority, a distinct
active native HUMAN identity and an unchanged root authority revision. Tenant
reads remain opaque to any principal other than that same active root controller.

This is not a silent migration or universal readiness claim. Existing organizations
remain unchanged until both actors complete the API journey. The onboarding
`recorded_policy_key` now reflects the latest successful adoption when present;
`current_policy_ready` is computed from the original controller's active grants,
including capability, authority plane, and delegability, so a later revocation or
semantic mismatch makes readiness false. Its reported authority revision belongs
to that same original controller. The feature is considered
implemented at the code/schema level only after the migration and real PostgreSQL
HTTP/adversarial proofs pass; deployment/publication evidence remains separate.

## Decision

The application selects `tenant-controller-v21` only while creating a new native
organization. A private transaction-local policy selection primitive validates
that exact approved policy exists before the existing atomic root command runs.
The root provisioning fact records the selected immutable policy key on INSERT;
the database materializes its explicit grants in that same transaction. The
policy's versioned manifest is durable data, not a query over the capability
registry. New registry entries never become new controller permissions implicitly.

v6 is an explicit reviewed manifest: immutable v5 plus thirteen delegable
operational capabilities. The eight new administration/readback capabilities are
`booking.read_supply`, `catalog.read_configuration`, `communications.read_configuration`,
`requests.create_definition`, `requests.publish_definition_version`,
`requests.set_definition_active`, `requests.read_definitions`, and `requests.read_inbox`.
Five already-existing capabilities complete these selected public journeys:
`communications.configure`, `requests.submit`, `requests.read`, `requests.cancel`,
and `requests.party_override`. The last is an explicit tenant-bound operator
authority override, not requester impersonation or a capacity/lifecycle bypass.
No registry wildcard or all-operator grant is used. v6 has 42 policy grants;
under that historical default, existing root control grants produced 50 active
grants on a fresh native root.

v7 is the immutable v6 manifest plus exactly one delegable operational Query:
`queue.read_configuration`. It permits bounded service-queue configuration
inventory under current Party `operations.manage_supply` scope; it grants no
queue mutation or platform authority. v7 contains 43 policy grants; together
with eight existing root-control grants a fresh root has 51 active grants.

This is a pre-production ADAPT of the creation default, not an authority backfill.
No existing principal receives these grants from migration or provisioning replay.
`requests.record_result`, `requests.complete`, and `requests.fail` are deliberately
not added: they need a separately governed system/worker HTTP composition, not an
ordinary operator grant or automatic exposure of internal processing endpoints.
Existing organizations remain subject to the governance blocker above.

Keep the existing eight tenant-control grants and four operational Representations.
The original immutable v1 policy adds the following explicitly delegable grants:

| Authority plane | Additional capabilities |
| --- | --- |
| Tenant control | `agent.policy.read`, `agent.manage_policy`, `integration.provision`, `integration.read`, `integration.manage_authority`, `integration.suspend`, `delegation.create`, `delegation.revoke` |
| Operational | `organization.bootstrap`, `catalog.manage`, `booking.manage_supply`, `discovery.manage`, `onboarding.read`, `business.get_info`, `catalog.search_offerings`, `catalog.get_offering_details`, `parties.register`, `parties.lookup`, `appointments.find_slots`, `appointments.book`, `appointments.read`, `appointments.cancel`, `appointments.reschedule`, `appointments.subject_override`, `appointments.day_board` |

Revision 0037 appends v2: the same manifest plus delegable tenant-control
`agent.read` (26 additional grants, 34 active grants in total). It only inserts
one private catalog row, with no table rewrite, privilege change or root backfill.
The v1 manifest and existing roots remain unchanged. This is an explicit reviewed
default, not automatic inheritance of capability registry additions.

These grants support configuration, the native booking journey and bounded
human/agent/integration assignment. They do not imply all Request Engine operations.

Revision 0038 appends v3 = immutable v2 plus delegable operational
`authority.read_self`, for 35 active grants on new roots. This permits the
[self-authority relationship read](self-authority-inspection.md), not arbitrary
Principal or resource administration. No existing grants or root facts change.
The appointment subject override is explicit and tenant-bound; it is not a bypass
of capacity, lifecycle, revision, idempotency or owner checks. Workloads still
receive only the authority their HUMAN sponsor explicitly assigns, and AGENT
policy/risk checks remain separate. No platform-plane grant is included.

Revision 0053 appends v4 = immutable v3 plus delegable tenant-control
`controller_policy_upgrade`, the dedicated capability for the governed
[controller-policy upgrade](auth-production-completion-plan.md) command. It is an
explicit engineering decision made while the product is pre-production: without a
policy that grants the capability, the command is unreachable because the command
requires an active `controller_policy_upgrade` grant (`assert_staff_manager`).
v4 grants only that one operational capability; it adds no product capability and
does not widen the earlier manifest. It exists so a legitimately authorized tenant
operator can run the E1 upgrade ceremony; it is not an automatic backfill. Existing
roots keep their original selected policy and receive no new grant, and no platform
ceremony is performed by the migration. This is a deliberate, documented deviation
from the "no new policy version" default of the E1 plan section; the reason is that
the command would otherwise be dead code for every current root.

## Replay, compatibility and rollout

Previously created roots retain their original policy, including the absence of
this newer policy. Do not backfill, upgrade or restore their grants on replay.
Changing the default policy in a future application version must not rewrite a
previously committed root. Existing low-level root commands retain their minimum
policy when no explicit transaction-local selection is supplied; ordinary HTTP
creation always selects the approved manifest. The HTTP body cannot select
capabilities, a policy manifest, a Principal, an authority plane or a grantor.

Policy manifests and the root's selected policy are immutable provenance. A policy
change appends another version; it does not edit v1. Upgrading an existing root or
staff Principal now has a separate governed command
(`POST /v1/controller-policy-upgrades`, revision 0053) that adds only the target
policy's missing capabilities within the actor's current delegable ceiling; it is
never a silent authorization and it never restores a revoked grant. A root with no
recorded policy selection remains outside the v1-v6 transition contract and needs
a separately accepted governance operation. Deploy the
additive migration before the new application. The
private process must check the selection function is callable and the owner-selected
version exists at startup and readiness, failing closed on an older schema. Roll
forward; do not rewrite or downgrade applied history.

This private-process rollout requires a controlled maintenance window: the older
0035 process intentionally rejects the selector as an unexpected callable
privilege, while the newer process requires it. Drain the private provisioning
endpoint, apply 0036, replace that process and require readiness before reopening
it. Do not claim zero-downtime mixed-version private-control deployment. The
ordinary native tenant API does not gain this private function privilege.

## Connection and consistency design

READ authenticated subject and current platform authority; PLAN native identities,
idempotency intent and the application-selected policy; select that approved
policy transaction-locally; LOCK creator then native identity through the existing
root command; VALIDATE current HUMAN/plane/revision/capability and credentialed
target; WRITE Organization/Party/Principal/binding/membership/grants; EMIT the root
fact and immutable selected-policy provenance in that same transaction.

This is a CONTROLLED initial provisioning policy change preserving HARD authority,
tenant equality, atomicity, idempotency, privilege and provenance guarantees.
The policy catalog is private global configuration, never tenant-owned state.
No direct app/worker table grant, public callable function or external network I/O
is introduced. The private selector grants no authority by itself: only the
existing authorized root creation boundary can insert the root fact.

DDL adds nullable provenance to existing roots without rewriting/backfilling
them, then establishes the default only for future INSERTs. Trigger installation
takes the normal bounded schema lock. There is no production-scale data transform.

## Required falsification evidence

- The HTTP bootstrap-to-native-controller journey configures bookable supply and
  governs an integration/agent without manually seeding manager capabilities.
- Catalog keys match existing capability authority planes; the expected manifest
  is checked independently, never computed from the code under test.
- Unknown selected policies and invalid native targets roll back all root effects.
- Same-key concurrency creates one root and one initial grant set.
- Replaying after revocation does not restore authority; pre-policy roots remain
  unchanged after upgrade/replay.
- Manifest/root-policy mutation and app/worker direct access are rejected.
- Runtime role topology, current-product PostgreSQL 18 and Python-quality pass.

## Agent creation handoff

The native controller journey also governs an AGENT using the same initial policy.
Tenancy's existing command `POST /v1/agents` (`agent_provision`, `agent.provision`)
now returns `authority_revision` separately from `profile_revision`. The former
is the actual Principal revision read in the creation transaction under an explicit
tenant predicate, then recorded in the idempotent result. It is not a guessed
initial value or a synonym for the profile revision. There is no new capability,
database privilege, migration or tool projection for this response addition.
HUMAN/sponsor authority, required idempotency and existing failure semantics remain.

Clients can provision, assign bounded authority while pending, set agent risk/tool
policy, and activate using only HTTP-returned revisions. Provisioning responses
are `Cache-Control: no-store`. Replays retain the original revisions and never
repeat the workload secret; they do not pretend to be current-state queries.
Older persisted replay records without the new field return `authority_revision:
null`, not a fabricated revision or a re-executed provisioning command. Complete
agent inspection/refresh is provided separately by `agent_list` / `agent_get`
under explicit `agent.read`; see `agent-governance-inspection.md`. Clients must
not retry stale revisions blindly or treat creation replay as a refresh.

This contract does not certify completion of all required validation or production
acceptance. Track executed evidence in `auth-implementation-status.md`.


## v7 additive transition and local proof

Migration `0040_tenant_controller_v7` appends one private manifest row and expands
the two adoption target constraints to accept v6/v7. It preserves historical
functions' identity/recovery checks, authority revisions, lock ordering, revoked
grant rejection, receipt replay and existing ACLs. Function edits require unique
anchors and abort the transactional migration if the installed definition differs.
No principal, grant, root fact, pending request or adoption fact is backfilled.
Normal new consent targets v7; exact replay returns its previously recorded target.
Apply accepts only v1-v5 to v6 or v1-v6 to v7. V7 self-adoption is rejected.

Local PostgreSQL 18.6 evidence covers immutable v6/v7 manifests, fresh v7
provisioning, revocation-safe replay, all six legacy source policies, existing
native-auth adoption and (until the 2026-10-23 rebaseline removed its subject)
a physical populated 0039-to-head transition preserving old authority and
applying an original v6 consent. That populated-upgrade proof is historical: no
pre-rebaseline database can upgrade into the current baseline. Exact-head CI and
deployed schema/application compatibility remain separate.


## v9 front-desk authority (migration 0044)

Browser review showed a v8 clinic owner could not create a walk-in queue, run the
Today console's live queue or edit the business profile/contacts, and because
staff authority replacement forbids self-replacement and is capped at the actor's
delegable ceiling, nobody in the clinic could ever obtain that authority.
`tenant-controller-v9` is immutable v8 plus exactly these delegable operational
grants, each the capability of a current owner HTTP operation used by the Today
console, queue setup or the business profile:

| Capability | Owner operation(s) |
| --- | --- |
| `queue.configure` | `queue_service_queue_create` |
| `queue.list`, `queue.staff_read` | `queue_list`, `queue_staff_read` |
| `queue.check_in` | `queue_check_in` (reservation check-in and walk-in admission) |
| `queue.call_next`, `queue.skip`, `queue.mark_no_show` | live queue commands |
| `queue.operator_select`, `queue.recall_hold`, `queue.release_recall_hold` | triage commands |
| `service_session.start`, `service_session.complete` | start creates the ServiceSession the Today console completes |
| `appointments.confirm_attendance`, `appointments.record_arrival_estimate` | Today appointment actions |
| `organization.manage_profile` | `tenancy_organization_profile_update`, `tenancy_organization_contacts_replace` |

Deliberately excluded: `queue.join`/`queue.leave`/`queue.status` (subject-scoped
public operations; staff walk-ins use `queue.check_in`), `queue.manage_intake`
(no HTTP operation currently exposes it), `queue.subject_override` (not runtime
available), queue history/workload classification, service pause/resume/read,
resource activity and every platform-plane capability. v9 has 59 policy grants; a
fresh native root holds 67 active grants. Migration `0044` inserts one catalog row,
widens both adoption target constraints to v6-v9 and re-creates the consent/apply
definer functions through unique anchors; pending consent keeps its recorded
target. No existing principal, grant, root fact or consent is changed by the
migration. Proof: `tests/db/test_initial_controller_policy.py`,
`tests/db/test_tenant_controller_v9_adoption.py` (adoption delta on head; its former
populated 0043→head half became historical at the 2026-10-23 rebaseline),
`tests/e2e/test_tenant_controller_v9_front_desk_http.py` and the adoption HTTP
journeys in `tests/e2e/test_controller_policy_adoption_http.py`.

## v10 appointment notes (migration 0003)

Booking added append-only staff notes on appointments (migration
`0002_reservation_notes`, owner command `appointments_note_add`, capability
`appointments.annotate`; reading notes stays under `appointments.day_board`, held
since v1). Because staff authority replacement is capped at the actor's delegable
ceiling, a v9 owner could neither write notes nor delegate note-taking to front-desk
staff or agents. `tenant-controller-v10` is immutable v9 plus exactly one delegable
operational grant, `appointments.annotate`. It carries no lifecycle, capacity or
platform-plane authority. v10 has 60 policy grants; a fresh native root holds 68
active grants (7 revoked staff-root replacements unchanged).

Migration `0003_tenant_controller_v10` inserts one catalog row (v9 grants plus the
one grant), widens both adoption target constraints to v6-v10 and re-creates
`request_cmd.request_controller_policy_adoption` and
`request_platform.apply_controller_policy_adoption` from their installed text
through unique anchors: new consent targets v10 from v1-v9 sources, apply admits
v1-v9→v10 while already-recorded v6/v7/v8/v9 consent keeps its target, and v10
self-adoption is rejected (`55000`). No existing principal, grant, root fact or
consent is changed; downgrade is refused. Proof:
`tests/db/test_initial_controller_policy.py` (exact v10 delta against an
independent oracle, fresh-root counts), `tests/db/test_tenant_controller_v9_adoption.py`
(v8→v10 and v9→v10 exact deltas, self-adoption rejected) and the adoption HTTP
journeys in `tests/e2e/test_controller_policy_adoption_http.py`.

## v11 routine staff authority (migration 0017)

Owner decision (2026-11-10, firm): the assistant (AGENT principal) works like staff;
by default it can do whatever employees do, and correcting a person's name is
something every staff user must be able to do. Restrictions are opt-in by the owner,
never the default. A systematic audit (capability registry × owner policy × staff
presets × the assistant's grant list × agent risk classification × panel labels)
showed that a v10 owner held neither `parties.rename` nor its undo
`parties.rollback_identity`. Because staff authority replacement
(`replace_staff_authority`) and agent authority replacement
(`replace_agent_authority`) are capped at the actor's *active delegable* grants and
the governed `controller_policy_upgrade` forbids self-upgrade, nobody in such a
business could ever obtain them: not the owner, not the receptionist, not the
assistant. The same held for other routine work that existed as owner operations
but was never added to a policy version.

`tenant-controller-v11` is immutable v10 plus exactly these 44 delegable grants
(all operational except `identity.binding.read`, tenant control), each the
capability of a current owner HTTP operation:

| Group | Capabilities |
| --- | --- |
| Party corrections (all undone by `parties.rollback_identity`, history append-only) | `parties.rename`, `parties.rollback_identity`, `parties.read_revisions`, `parties.add_contact_point`, `parties.deactivate_contact_point`, `parties.confirm_contact_point`, `parties.classify_contact_point`, `parties.add_document`, `parties.add_administrative_identifier`, `parties.lookup_administrative_identifier`, `parties.read_relationships`, `parties.manage_relationships`, `parties.deactivate` |
| Holder journeys the assistant runs (migrations 0010/0013; delegable only if the owner holds them) | `appointments.read_own`, `waitlist.join`, `waitlist.leave`, `waitlist.read`, `waitlist.read_own`, `waitlist.accept_offer`, `waitlist.decline_offer`, `requests.request_third_party_consent`, `requests.respond_third_party_consent`, `requests.read_third_party_consent` |
| Floor work | `service_session.pause`, `service_session.resume`, `service_session.read`, `queue.staff_history_read`, `resource_activity.start`, `resource_activity.end`, `resource_activity.read` |
| Live-capacity configuration of the owner's own business (revisable) | `live_capacity.read`, `live_capacity.customer_read`, `live_capacity.evaluate_intake`, `live_capacity.configure_estimate`, `live_capacity.configure_scope`, `workload.list`, `workload.create`, `workload.update`, `workload.deactivate`, `queue.classify_expected_workload` |
| Reads and self-service | `communications.read_summary`, `staff.manage_own_admin_contact`, `staff.confirm_own_admin_contact`, `identity.binding.read` |

Deliberately excluded, each with its reason in
`tests/fixtures/owner_authority_oracle.py` (`OWNER_AUTHORITY_EXCLUSIONS`):
authority over authority (`parties.verify_contact_possession`,
`parties.manage_representations` — AUTHORITY_CHANGE, owner decision pending),
`operational_recovery.*` (mass reschedule/communication and automation autonomy;
owner decision pending), cross-tenant `identity_exchange.*` (privacy decision
pending), the historical `operational_copilot.*` surface, subject-only commands
without a staff or holder path (`queue.join|leave|status`, `reminders.*`),
`queue.manage_intake` (no HTTP operation), `identity.link_self` (self-service) and
`staff.plan_authority` (satisfied by `staff.manage_authority`). v11 has 104 policy
grants; a fresh native root holds 112 active grants.

Agent execution is a separate ceiling: an AGENT may execute an operation only when
its capability has a risk class (`agent_policy_http` denies unclassified ones).
Together with v11, `parties.add_contact_point`, `parties.add_document`,
`parties.deactivate_contact_point` (restored by rollback), `requests.cancel` and
`queue.leave` are classified `reversible_write`. Since 2026-11-24 (owner decision: the
assistant records the patient's insurance from chat) `parties.add_administrative_identifier`
is `reversible_write` too: additive, never overwriting, without an undo operation yet, so it
shares `parties.add_document`'s class (see `third-party-identity.md`). No policy version
changed: the grant is in v11. Commands that stay unclassified are
listed with reasons in `AGENT_UNCLASSIFIED_COMMANDS` of the same oracle.

Migration `0017_tenant_controller_v11` inserts one catalog row (v10 grants plus the
delta), widens both adoption target constraints to v6-v11 and re-creates the
consent/apply definer functions from their installed text through unique anchors:
new consent targets v11 from v1-v10 sources, apply admits v1-v10→v11 while every
already-recorded consent keeps its target, and v11 self-adoption is rejected
(`55000`). No existing principal, grant, root fact or consent is changed; downgrade
is refused. Existing businesses obtain v11 only through the dual-consent adoption
(root consent `POST /v1/controller-policy-adoptions`, platform apply
`POST /v1/platform/controller-policy-adoptions/{id}:apply`).

Proof: `tests/db/test_initial_controller_policy.py` (exact v11 delta against the
reviewed oracle, fresh-root counts), `tests/db/test_tenant_controller_v9_adoption.py`
(v8/v9/v10→v11 exact deltas, v11 self-adoption rejected),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v10 sources over HTTP) and
`tests/architecture/test_owner_authority_coverage.py`, which fails when a runtime
tenant capability is neither owner authority nor a documented exclusion, or a
runtime tenant command is neither agent-classified nor a documented exclusion — so
this class of gap cannot silently return. Adding a new tenant capability therefore
requires an explicit decision: a new policy version or a reasoned exclusion.


## v12 third-party authority (migration 0019)

Owner decisions of 2026-11-10 (`request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md` §3, phases T0/T1): the
authority over an appointment is the patient's; the clinic registers the parent or legal
guardian of a minor (birth certificate and the parent's ID, or the court order) until the
minor turns 18; another adult acts only with the holder's authorization given from the
holder's own number (book/change/cancel, at most 90 days, revocable) or by a per-change
request that expires (24 h or the appointment start) and then goes to staff; the patient
agent loses the operator override (`appointments.subject_override`).

`tenant-controller-v12` is immutable v11 plus exactly these 6 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `channels.attest_inbound_contact` | the WhatsApp agent sends the sender's number so the engine (not the agent's code) decides who may act; no policy contained it, so no agent could hold it |
| `parties.manage_representations` | staff register a guardian of a minor (or an authorized contact) after seeing the documents; still AUTHORITY_CHANGE and HUMAN-only, never agent-executable |
| `parties.authorize_representative` | the holder authorizes or revokes another person from their own number (agent risk `reversible_write`) |
| `parties.read_own_representations` | the holder (or representative) reads their own current authorizations |
| `requests.list_unanswered_third_party_consent` | HUMAN staff list requests the holder never answered |
| `requests.review_third_party_consent` | HUMAN staff record their follow-up; unclassified for agents |

`parties.manage_representations` left `OWNER_AUTHORITY_EXCLUSIONS`;
`requests.review_third_party_consent` is in `AGENT_UNCLASSIFIED_COMMANDS`. v12 has 110
policy grants; a fresh native root holds 118 active grants. Migration
`0019_tenant_controller_v12` follows the 0017 pattern: one catalog row, adoption target
constraints widened to v6-v12, consent targets v12 from v1-v11 sources, apply admits
v1-v11→v12 (recorded consents keep their target), v12 self-adoption rejected (`55000`),
no backfill, downgrade refused. A business on v10 or v11 obtains the delta only through
the platform-approved adoption; until then the agent provisioning skips the grants the
owner does not hold.

Proof: `tests/db/test_initial_controller_policy.py` (exact v12 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8/v9/v10/v11→v12),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v11 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v13 patient profile and intake link (migration 0022)

Owner decisions of 2026-11-10 (`request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md` §2, §7.1, §7.2, phases
T2/T3): patient data passes between clinics only with the patient's «sí» given from their
own number; cédula and insurance are collected through a one-time secure link, never in
WhatsApp chat.

`tenant-controller-v13` is immutable v12 plus exactly these 3 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `identity_exchange.subject_lookup` | the WhatsApp agent asks whether a platform profile can be offered to a first-time sender or saved (two booleans, no clinic) |
| `identity_exchange.subject_consent` | the agent records the patient's own consent from their number to save, reuse here, or revoke the profile (agent risk `low_impact_write`; HUMAN principals are refused) |
| `parties.issue_intake_link` | the agent sends the sender a one-time form link for cédula and insurance (agent risk `low_impact_write`) |

Staff read the link states with `parties.lookup` (no new staff grant). v13 has 113
policy grants; a fresh native root holds 121 active grants. Migration
`0022_tenant_controller_v13` follows the 0019 pattern (one catalog row, adoption target
constraints widened to v6-v13, consent targets v13 from v1-v12 sources, apply admits
v1-v12→v13, v13 self-adoption rejected, no backfill, downgrade refused). **No business is
adopted by the migration**: the dev business (on v12) obtains the delta only through the
platform-approved adoption v12→v13; until then the agent's T2/T3 calls answer
`403 capability_required` and the agent behaves as if nothing were available.

Proof: `tests/db/test_initial_controller_policy.py` (exact v13 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v12→v13),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v12 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v14 subject change and closure offers (migration 0025)

Owner request of 2026-11-11 (reception books under the wrong person and could only cancel
and rebook) and owner decision of 2026-11-10 (design §4, phase T4: a closed day offers
held alternatives to every affected patient, paced, with a staff call list).

`tenant-controller-v14` is immutable v13 plus exactly these 4 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `appointments.change_subject` | staff move an appointment to the right patient, or correct whether it is for a patient or a visitador médico (`appointments_change_visit_kind`, 2026-11-20, no policy upgrade) (HUMAN only; agent risk ceiling irrelevant: the operation refuses AGENT principals) |
| `appointments.closure_offers_start` | the panel (or the owner's bot for the business Party) offers held times after a closure (risk `external_commitment`) |
| `appointments.closure_offers_read` | progress and the call list |
| `appointments.closure_offers_manage` | stop sending, record a call (HUMAN only) |

The patient's answer reuses `appointments.reschedule` / `appointments.read` (the
assistant needs no new grant). v14 has 117 policy grants; a fresh native root holds 125
active grants. Migration `0025_tenant_controller_v14` follows the 0019/0022 pattern
(adoption targets v6-v14, consent targets v14 from v1-v13 sources, apply admits
v1-v13→v14, v14 self-adoption rejected, no backfill). **No business is adopted by the
migration.** Proof: `tests/db/test_initial_controller_policy.py` (exact v14 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v13→v14),
`tests/e2e/test_controller_policy_adoption_http.py` (v6-v13 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v15 queue turns (migration 0027)

Owner request of 2026-11-11 (design `fila`, phases Q0-Q2; see
`docs/architecture/queue-turns.md`): the WhatsApp assistant gives the client a turn
number for today, how many are ahead and a range, takes «ya llegué» and «ya no voy»
from the client's own number, and the owner configures each queue's turn policy.

`tenant-controller-v15` is immutable v14 plus exactly these 6 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `queue.join` | the assistant takes a remote turn for the holder of the sender's number (was a subject-only exclusion) |
| `queue.status` | the client's own ticket (`queue_ticket_status`) and the staff status read |
| `queue.leave` | «ya no voy» (was a subject-only exclusion) |
| `queue.read_own` | the holder's turns (`queue_tickets_list_mine`, new) |
| `queue.arrive` | «ya llegué» (`queue_ticket_arrive`, new, `low_impact_write`) |
| `queue.configure_policy` | the queue's turn policy (`queue_service_policy_update`, new, `reversible_write`; panel or the owner's bot) |

v15 has 123 policy grants; a fresh native root holds 131 active grants. Migration
`0027_tenant_controller_v15` follows the 0019/0022/0025 pattern (adoption targets
v6-v15, consent targets v15 from v1-v14 sources, apply admits v1-v14→v15, v15
self-adoption rejected, no backfill). **The migration adopts no business.** The dev
organization was moved v12→v15 on 2026-11-11 by the owner-approved dual-consent
adoption, outside this migration. Proof: `tests/db/test_initial_controller_policy.py`
(exact v15 delta), `tests/db/test_tenant_controller_v9_adoption.py` (v8…v14→v15),
`tests/e2e/test_controller_policy_adoption_http.py` (v6-v14 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v16 queue order facts (migration 0032)

Owner request of 2026-11-11 (F7g, `docs/v3/44-queue-order-facts.md`): the front desk
moves a turn up/down or to a position and marks urgent, preferential (Ley 352-98,
embarazadas, Ley 5-13) and visitor («visitador médico») turns; the patient may step out
from WhatsApp and keep their place.

`tenant-controller-v16` is immutable v15 plus exactly these 2 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `queue.place` | `queue_entry_place` (`reversible_write`): put a waiting turn just before another one of today, or last |
| `queue.set_priority` | `queue_entry_set_priority` (`reversible_write`) and the optional `priority` of check-in / join |

The patient's step-out reuses `queue.recall_hold` / `queue.release_recall_hold` (in the
manifest since v9; now classified `low_impact_write` so the assistant can execute them
when granted) with holder authority. v15 lacked nothing else for front-desk parity with
these features (`queue.skip`, `queue.operator_select`, `queue.call_next`,
`queue.check_in` and `queue.staff_read` are v9 grants; `queue.manage_intake` still has no
HTTP operation). v16 has 125 policy grants; a fresh native root holds 133 active grants.
Migration `0032_tenant_controller_v16` follows the 0027 pattern (adoption targets
v6-v16, consent targets v16 from v1-v15 sources, apply admits v1-v15→v16, v16
self-adoption rejected, no backfill). **The migration adopts no business.** Default staff
role templates live in the business app (`request-engine-app/packages/roles`), not in
this repository. Proof: `tests/db/test_initial_controller_policy.py` (exact v16 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v15→v16),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v15 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v17 return a called turn (migration 0034)

Live test as the secretary (2026-11-11, after v16 was adopted in development): once a
turn was called the desk's only exit was «No se presentó» (terminal). `tenant-controller-v17`
is immutable v16 plus exactly one delegable operational grant:

| Capability | Why the owner holds it |
| --- | --- |
| `queue.return_to_waiting` | `queue_entry_return_to_waiting`: a called patient who is not at the desk goes back to waiting (`keep_place`, `next`, `end`) |

It is a separate capability rather than part of `queue.call_next` (a server-selected
advance without a revision fence): it reverses one specific call under a revision fence.
Like `queue.call_next` it stays unclassified for AGENT principals (physical front-desk
action; owner decision pending). v17 has 126 policy grants; a fresh native root holds
134 active grants. Migration `0034_tenant_controller_v17` follows the 0032 pattern
(adoption targets v6-v17, consent targets v17 from v1-v16 sources, apply admits
v1-v16→v17, v17 self-adoption rejected, no backfill). **The migration adopts no
business.** Proof: `tests/db/test_initial_controller_policy.py` (exact v17 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v16→v17),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v16 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v18 receivables (migration 0037)

Owner request of 2026-11-12 (`request-engine-app/docs/planes/agente-de-equipo-y-cobros.md`
§5, phase E2; see `docs/architecture/receivables.md`): the business's billing system
reports what each patient owes and the engine reminds them.

`tenant-controller-v18` is immutable v17 plus exactly these 5 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `receivables.ingest` | to give it to the billing system's INTEGRATION principal (`receivables_upsert`; unclassified for agents) |
| `receivables.read` | staff list «who owes» and read the reminder policy |
| `receivables.read_own` | to give it to the patient assistant (holder read with `X-RE-Inbound-Contact`) |
| `receivables.manage` | staff mark paid / cancel / record an opt-out (`external_commitment`; the agent only under a staff delegation) |
| `receivables.configure` | reminder policy and authorized payment domains (`reversible_write`) |

v18 has 131 policy grants; a fresh native root holds 139 active grants. Migration
`0037_tenant_controller_v18` follows the 0034 pattern (adoption targets v6-v18, consent
targets v18 from v1-v17 sources, apply admits v1-v17→v18, v18 self-adoption rejected, no
backfill). **The migration adopts no business.** Proof:
`tests/db/test_initial_controller_policy.py` (exact v18 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v17→v18),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v17 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v19 notification preferences (migration 0042)

Owner request of 2026-11-12 (`request-engine-app/docs/planes/notificaciones-genericas.md`
§2.4, phase N2; see `docs/architecture/notification-programs.md`): a client opts out of a
notice category by chat and staff read or record a client's choice.

`tenant-controller-v19` is immutable v18 plus exactly these 4 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `communications.preferences_read_own` | to give it to the patient assistant (holder read with `X-RE-Inbound-Contact`) |
| `communications.preferences_set_own` | to give it to the patient assistant (the client's own opt-in/out by chat; `reversible_write`) |
| `communications.preferences_read` | staff read a client's choices and consent records |
| `communications.preferences_manage` | staff record a client's choice (`reversible_write`; the agent only under a staff delegation) |

v19 has 135 policy grants; a fresh native root holds 143 active grants. Migration
`0042_tenant_controller_v19` follows the 0037 pattern (adoption targets v6-v19, consent
targets v19 from v1-v18 sources, apply admits v1-v18→v19, v19 self-adoption rejected, no
backfill). **The migration adopts no business.** Proof:
`tests/db/test_initial_controller_policy.py` (exact v19 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v18→v19),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v18 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v20 complete arrival-order queue (migration 0054)

Owner decision of 2026-11-14 (ADR 0030;
`request-engine-app/docs/planes/fila-avisos-y-seguimiento.md` §9): the queue is part of
the business configuration, so the owner must hold the new Queue capabilities to use
them and to hand them on to staff or the assistant.

`tenant-controller-v20` is immutable v19 plus exactly these 4 delegable operational
grants:

| Capability | Why the owner holds it |
| --- | --- |
| `queue.configure_sessions` | configure the queue's sessions (tandas) and their days (`reversible_write`) |
| `queue.report_delay` | tell waiting patients that a session starts late (`low_impact_write`) |
| `queue.issue_turn` | the desk gives a patient a turn by phone, for today or a later day (`low_impact_write`) |
| `queue.read_metrics` | read served per session, pace, refused requests and absences (query) |

v20 has 139 policy grants; a fresh native root holds 147 active grants. Migration
`0054_tenant_controller_v20` follows the 0042 pattern (adoption targets v6-v20, consent
targets v20 from v1-v19 sources, apply admits v1-v19→v20, v20 self-adoption rejected, no
backfill). **The migration adopts no business.** Proof:
`tests/db/test_initial_controller_policy.py` (exact v20 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v19→v20),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v19 sources) and
`tests/architecture/test_owner_authority_coverage.py`.

## v21 waiting-room screen read (migration 0061)

Owner decision of 2026-11-26 (`request-engine-app/docs/planes/pantalla-de-sala-de-espera.md`
§13.2): each business authorizes a waiting-room screen with an engine credential that
holds **only** `queue.display_read`. The app creates that INTEGRATION Principal with the
owner's own session and keeps the workload token server-side. The engine lets a HUMAN
controller hand an integration only operational capabilities it holds as **delegable**
(`replace_integration_authority_state`), so the owner must hold the display read
delegable.

`tenant-controller-v21` is immutable v20 plus exactly this delegable operational grant:

| Capability | Why the owner holds it |
| --- | --- |
| `queue.display_read` | give it alone to the screen's integration credential (query; codes, room and counts, never personal data) |

v21 has 140 policy grants; a fresh native root holds 148 active grants. Migration
`0061_tenant_controller_v21` follows the 0054 pattern (adoption targets v6-v21, consent
targets v21 from v1-v20 sources, apply admits v1-v20→v21, v21 self-adoption rejected, no
backfill). **The migration adopts no business:** an organization created before it
(v20 or older, e.g. the local dev stack) must adopt v21 through the existing dual-consent
flow (`controller_policy_adoption_request_create` by the owner, then the platform
approval) before its owner can provision a screen; until then `integration_manage_authority`
answers `403 integration_governance_forbidden`. Proof:
`tests/db/test_initial_controller_policy.py` (exact v21 delta),
`tests/db/test_tenant_controller_v9_adoption.py` (v8…v20→v21),
`tests/e2e/test_controller_policy_adoption_http.py` (v1-v20 sources),
`tests/architecture/test_owner_authority_coverage.py` and
`tests/e2e/test_queue_display_integration.py` (the owner provisions a display-only
integration).

### Provisioning a display-only integration (the app's calls)

Every call is made with the owner's (HUMAN) bearer and `X-RE-Organization-ID`; commands
carry `Idempotency-Key`. Integration governance refuses AGENT and INTEGRATION actors.

1. `integration_provision` — `POST /v1/integrations`
   `{"identity_authority_id": "<workload identity authority>", "credential_expires_at": "<RFC 3339 with offset>", "provenance_reference": "pantalla:<screen id>"}`
   → `201 {principal_id, workload_identity_id, credential_id, binding_id, authority_revision, status: "pending", workload_token}`.
   The token is returned once (a replay returns `workload_token: null`).
2. `integration_manage_authority` — `PUT /v1/integrations/{principal_id}/authority`
   `{"expected_authority_revision": <from 1>, "desired_capabilities": ["queue.display_read"], "provenance_reference": "..."}`
   → `{authority_revision}`.
3. `integration_activate_command` — `POST /v1/integrations/{principal_id}:activate`
   `{"expected_revision": <from 2>, "provenance_reference": "..."}` → `{authority_revision}`.
   (The deprecated `PUT …/status` with `target_status` still works.)
4. The BFF reads `queue_display_read` — `GET /v1/queues/{queue_id}/display` with
   `Authorization: Bearer <workload_token>` and `X-RE-Organization-ID`, and may subscribe
   to `GET /v1/changes/stream?topics=queue_display`.
5. Rotate before expiry: `integration_credential_rotate` —
   `POST /v1/integrations/{principal_id}/credentials:rotate`
   `{"expected_revision": <current authority_revision>, "credential_expires_at": "...", "provenance_reference": "..."}`
   → `{credential_id, authority_revision, workload_token}`; the old token is rejected at once.
6. Remove the screen: `integration_revoke_command` — `POST /v1/integrations/{principal_id}:revoke`
   `{"expected_revision": <current>, "provenance_reference": "..."}`; the credential is
   destroyed (`401 credential_invalid`). `integration_suspend_command` (`:suspend`) pauses
   it reversibly (`403 identity_binding_suspended`) and `:activate` resumes it.
7. Read state: `integration_read` / `integration_list` (`GET /v1/integrations[/{id}]`)
   give `authority_revision`, `status`, `capabilities` and credential `expires_at`.

The credential lifetime is the caller's choice (`credential_expires_at`); the engine
does not renew it. The workload identity authority is the deployment's (the app already
uses `INTEGRATION_WORKLOAD_AUTHORITY_ID` / `AGENT_WORKLOAD_AUTHORITY_ID` for receivables).
