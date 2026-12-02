# Tenancy module

Owns `Organization`, `Principal`, `Party`, and `Representation` semantics and local authority materialization.

Primary concerns: hard tenant boundary, authority snapshots/revocation coordination, actor/party distinction, and exact policy/representation provenance.

Other modules consume only public tenancy contracts; participant roles or external correlations never become authorization by implication.

## Private platform provisioning

`api/native_platform_provisioning.py` owns native provisioner and organization-root
creation transport; `api/platform_provisioner_management.py` owns the provisioner
read projection and lifecycle transport (`list`/`get`/`suspend`/`reactivate`/`revoke`).
`api/platform_organization_reads.py` owns the private platform organization
projection (`GET /v1/platform/organizations` and
`GET /v1/platform/organizations/{organization_id}`) under the explicit
`platform.organization.read` capability. The projection is read-only, keyset
paginated, never exposes tenant-internal authority, and returns `404` for an
absent organization without creating a second organization authority path.
Their typed application commands and queries execute through the dedicated
platform-control and platform-read DB connections. The separate HTTP entrypoint only
composes that supported API. See `docs/architecture/http-runtime-deployment.md` for
operation IDs, authentication, idempotency, revision, privilege and transaction
contracts. Native enrollment alone still grants no Principal or tenant authority, and
a provisioner does not become a member of the tenant it creates. Lifecycle changes
are revisioned, replayed idempotently, recorded in a private append-only audit fact
and protected by the last-platform-controller guard; reactivation never restores
revoked authority.

Native organization creation selects the versioned initial controller policy
documented in `docs/architecture/initial-controller-policy.md`. Its explicit
grants and policy provenance are atomic with the root; replay never upgrades
legacy roots or restores revoked authority. New capabilities are not inherited
automatically from the runtime registry.

Agent provisioning returns separate profile and authority revision snapshots,
allowing initial authority assignment without database access. Idempotent replay
preserves the original revisions and omits the one-time credential; historical
responses without an authority revision return null. This is not a current-state
inspection API. Separate `agent_list` / `agent_get` reads expose current profile
and authority revisions plus standing capabilities under current HUMAN
`agent.read` authority. They do not expose credentials or claim effective access
to every Party/resource. See `docs/architecture/agent-governance-inspection.md`.

`GET /v1/me/authority` exposes the caller's current active Party relationships,
scopes and revisions under explicit operational `authority.read_self` authority.
It is self-only, bounded and advisory; it is not an arbitrary resource authorization
oracle. See `docs/architecture/self-authority-inspection.md` for the pending-validation
contract and immutable initial controller v3 policy.

## Identity binding inspection

`GET /v1/identity-bindings` and `GET /v1/identity-bindings/{binding_id}`
(`identity_binding_list` / `identity_binding_get`) expose the caller tenant's
identity bindings under explicit `identity.binding.read` authority: binding id,
principal id, authority id, status, revision and creation time. The projection is
tenant-opaque (a foreign or absent binding is indistinguishable and never
addressable), never exposes the binding subject or any verifier, and performs no
mutation.

## Identity binding lifecycle

`POST /v1/identity-bindings/{binding_id}:suspend`, `:reactivate` and `:revoke`
(`identity_binding_suspend` / `identity_binding_reactivate` /
`identity_binding_revoke`) own the tenant-local binding lifecycle under explicit
`identity.bind` authority (HUMAN only, `expected_revision`, `Idempotency-Key`).
Suspend/reactivate move an active binding to suspended and back; revoke is
terminal and never resurrects the row. Each command acquires the identity-topology
gate and the ordered active-staff-membership lock root before the specific binding
row, revalidates tenant controller continuity, and cannot remove the last
authenticatable controller. See
`docs/architecture/auth-production-completion-plan.md` (D1b) and
`docs/adr/0013-identity-security-decision-gates.md`.

## Party registry (S0b)

Owns `parties.register`, `parties.add_contact_point`, `parties.confirm_contact_point`,
the operator-granted corrections (`parties.rename`, `parties.add_document`,
`parties.deactivate_contact_point`, `parties.deactivate`),
`parties.rollback_identity`, `parties.lookup` and `parties.read_revisions`
(contract: `docs/v3/38-s0b-party-registry-contract.md`, §9 for the R2
authority/platform model). A Party is identity-only — never a CRM profile.
Attribution records two orthogonal durable facts: `source_kind`
(`operator`/`subject` — whose authority produced the change, derived from the
effective principal's kind; an integration principal relayed through an
admitted acting operator attributes to the operator) and `platform` (declared
by the trusted layer, never an authorization input). Every contact point is
created verified (§9.2); the confirm command remains for secondhand
information paths and the DB guard rejects downward flips. Phone lookup is
multi-match by design (shared family numbers). Identity documents
(cédula/passport) are unique per tenant, kind and normalized value. Correction
capabilities are grant-gated operator-only; bots hold only
register/add_contact_point/lookup, and bot-created Parties get a
"WhatsApp <number>" placeholder name corrected via `parties.rename`. Every
party mutation appends one full-identity revision to the append-only
`party_identity_revisions` ledger in the same transaction (§9.3); rollback
applies a prior snapshot as a new revision while verification stays monotone.

## Third-party authority (F1)

Lets one client act for another (a parent for a minor, a spouse) and lets the
engine tell a family's shared phone from a holder's own number, without a phone
number alone ever granting authority. Schema: migration
`0009_party_third_party_authority`. Routes live under `/v1/parties`
(`api/party_third_party_authority_routes.py`); every command needs
`Idempotency-Key`, runs in one tenant transaction, is audited and replays its
receipt. Staff commands are HUMAN-only (`403 party_authority_staff_only` for any
other principal kind even with the capability); missing, foreign or inactive
targets are an opaque `404`.

| operationId | Route | Capability |
| --- | --- | --- |
| `parties_classify_contact_point` | `POST /{party_id}/contact-points/{id}/classify` | `parties.classify_contact_point` |
| `parties_verify_contact_possession` | `POST /{party_id}/contact-points/{id}/verify-possession` | `parties.verify_contact_possession` |
| `parties_withdraw_contact_possession` | `POST /{party_id}/contact-points/{id}/withdraw-possession` | `parties.verify_contact_possession` |
| `parties_relationship_record` | `POST /{party_id}/relationships` | `parties.manage_relationships` |
| `parties_relationship_revoke` | `POST /{party_id}/relationships/{id}/revoke` | `parties.manage_relationships` |
| `parties_representation_grant` | `POST /{party_id}/representations` | `parties.manage_representations` |
| `parties_representation_revoke` | `POST /{party_id}/representations/{id}/revoke` | `parties.manage_representations` |
| `parties_relationships_list` | `GET /{party_id}/relationships` | `parties.read_relationships` |

- **Contact points** gain `role` (`primary`/`alternate`) and
  `belongs_to_party_id` (the number on this record is another Party's, e.g. the
  mother's phone on a child's record). **Possession**, not `verified`, is what
  makes a contact point appointment authority: `verified` only means an
  operator entered the value. Possession is staff-attested with a provenance
  note, only on an active contact point that is the Party's own, and one value
  per channel can be possessed by at most one Party in the tenant
  (`409 contact_possession_conflict`, never naming the other Party).
  Deactivating the contact point withdraws possession. Lookup views expose
  `role`, `belongs_to_party_id`, `possession_verified` and
  `possession_verified_at` additively.
- **Relationships** (`related_party_id` IS `kind` OF `party_id`: partner,
  guardian, child, caregiver, emergency_contact) are informative only and grant
  nothing. They move only from active to revoked; a duplicate active link is
  `409 party_relationship_exists`.
- **Client-to-client Representations** (path Party = the represented holder)
  are exact-scope (`appointments.book` and/or `appointments.manage`, one row per
  scope, never chained), always expire (`valid_until` required, in the future,
  at most 19 years ahead) and in F1 are recorded only by staff from a verified
  document or the holder in person. An optional `relationship_id` must be an
  active relationship between the two Parties. Revocation is final and
  idempotent. Booking consumes them only through
  `request_engine.lock_inbound_contact_party_authority`.

Other typed failures: `422 party_authority_input_invalid`,
`409 contact_point_possession_verified`, `409 contact_point_belongs_to_other_party`,
`409 party_representation_exists`, `404 party_relationship_not_found`,
`404 party_representation_not_found`.

## Business onboarding authority (docs/v3/44)

`organization.bootstrap` allows a freshly provisioned principal to establish
the tenant's root operational authority through
`POST /v1/organization/bootstrap-operational-authority`: it grants the four
`operations.manage_*` scopes as delegated Representations on an active
`organization` Party. It is bootstrap-only (idempotent replay, no general
Representation administration) and exposes the owner-backed
`has_active_organization_party` fact consumed by `GET /v1/onboarding/readiness`.

## Staff Representation delegation

Configuration owners require both the published capability (for example
`catalog.manage`) and an exact active `operations.manage_*` Representation of the
business Party. A current HUMAN `staff.manage_authority` manager delegates those
scopes to another active HUMAN staff member through
`PUT /v1/staff/members/{membership_id}/representations/{authority_party_id}`
(`staff_manage_representations`; body `expected_authority_revision`,
`desired_scopes`, `provenance_reference`; `Idempotency-Key`). It is a replace:
omitted staff-delegated scopes are revoked, `[]` revokes all. The manager may only
add scopes it holds through a delegable Representation (root provisioning or
self-bootstrap); delegated rows are never delegable, root rows are never revoked
and the actor cannot target itself. `GET /v1/staff/members/{membership_id}/representations`
(`staff_representations_list`, `staff.read`) shows active rows with `delegable` and
grantor. The PostgreSQL backstop is `request_engine.replace_staff_representations`
(migration `0005_staff_representations`): identity-topology gate, tenant staff root,
manager gate, target Principal FOR UPDATE (exact authority revision), Party FOR
SHARE, actor ceiling FOR SHARE, then writes. Representation writes bump the target
Principal's authority revision, so revocation denies the delegate's next
configuration request (INV-STAFF-REPRESENTATION-001). Agents can never perform
this delegation (AUTHORITY_CHANGE ban and HUMAN manager gate) and are never its
target.

## Agent operational Representation (configuration by the business agent)

A business AGENT may configure the business (hours, exceptions, holidays,
offerings, prices, profile/contacts, provider blocks) only with the same two
conditions as staff: the configuration capability (`catalog.manage`,
`booking.manage_supply`, `organization.manage_profile`, all classified
`reversible_write`) allowed by its policy, and an exact active
`operations.manage_*` Representation of the business Party. That Representation
is granted only by a current HUMAN `agent.manage_authority` manager through
`PUT /v1/agents/{agent_principal_id}/representations/{authority_party_id}`
(`agent_manage_representations`; body `expected_authority_revision`,
`desired_scopes`, `provenance_reference`; `Idempotency-Key`), read with
`GET /v1/agents/{agent_principal_id}/representations` (`agent_representations_list`,
`agent.read`). It is a replace (`[]` revokes all). The agent vocabulary is closed:
`operations.manage_profile`, `operations.manage_supply`, `operations.manage_terms`
(never `manage_discovery`). Rows are delegated and never delegable, inside the
grantor's own delegable ceiling, with grantor and provenance recorded. The
PostgreSQL backstop is `request_engine.replace_agent_representations` (migration
`0014_agent_representations`), with the staff function's lock order and an AGENT
same-tenant target check; terminal agent revocation (`agent_suspend` to `revoked`)
revokes the agent's Representations, while suspension makes them ineffective
because the agent Principal is inactive. Agents still cannot perform any
AUTHORITY_CHANGE operation, including this grant and `organization.bootstrap`
(INV-AGENT-REPRESENTATION-001, INV-AGENT-RISK-001).

## Identity-aware onboarding facts (E2)

Tenancy also publishes `contracts/onboarding_readiness.py`:
`has_active_organization_party` plus a tenant-scoped, PII-free
`OnboardingIdentityFactsReader`. The reader projects aggregated
identity/control facts (active controller, authenticatable controller,
recorded-policy readiness, staff-administration availability, observed time and
useful revisions) through the read-only SECURITY DEFINER function
`request_engine.read_onboarding_identity_facts`, which refuses any organization
other than the transaction's current tenant. The `GET /v1/onboarding/readiness`
projection itself is Onboarding-owned HTTP composition over the published
readers of Tenancy, Catalog, Booking, Queue and Communications; Tenancy does not
own that router.

## Staff administrative contacts (R2)

Staff (operator) principals register their OWN administrative contact
(`staff.manage_own_admin_contact`) and confirm it with a one-time 6-digit code
(`staff.confirm_own_admin_contact`; contract: `docs/v3/38` §9.2). RE owns the
durable intent: the code is stored only as a sha256 hash with a 15-minute
expiry and a 5-attempt limit, and ONE outbox event
(`staff.contact_verification_requested.v1`) carries the code verbatim as
transactional intent — delivery stays external (outbox → webhook transport →
WhatsApp). Verification is mandatory here, unlike patient contact points,
which are verified by provenance. `principal_id` is forced from the
authenticated actor; integration/relay callers get a typed 403. Replay of the
verification request never re-exposes a code, and the 0025 DB guard keeps
`verified` monotone even against direct SQL.

## Staff email invitations

`POST/GET /v1/staff/invitations` and the invitation detail/resend/revoke APIs
manage expiring invitations under current HUMAN `staff.invite` / `staff.read`.
Acceptance is a pre-tenant native-session operation requiring proof possession,
not email matching. It activates membership with no standing grants; authority
uses the existing preview/apply commands afterward. Communications receives a
closed-purpose delivery intent through an injected typed outbound port in the
same transaction. No patient Party/contact or second authentication path is
created. See `docs/architecture/staff-email-invitations.md` for lifecycle,
replay, delivery ambiguity, lock and deployment contracts.

Create and resend accept `delivery: "email" | "link"` (default `email`). With
`link` the inviter receives `acceptance_token` and `acceptance_url` (console
`/staff-invitations/{id}/accept#token=...` when the deployment URL is configured)
exactly once, in the command's no-store response, to share through any channel
(for example WhatsApp). Only the SHA256 digest and `delivery_channel` are stored;
reads and idempotent replays never return the proof again, so a lost link is
re-issued with `:resend` (which invalidates the previous proof and fences any queued
email). Link delivery needs neither the email secret store nor SMTP. The audit
records `delivery_channel` and `shareable_link_issued` (INV-STAFF-INVITATION-LINK-001).

Invitations by phone with a role (ADR 0023, migration `0046_staff_invitation_phone_role`):
`email` is optional when `delivery=link`; `recipient_phone_e164` (normalized E.164, for
display/sharing only, never an acceptance proof and never copied into audit) and
`intended_capabilities` (≤ 128) are optional. A role requires the inviter to hold
`staff.manage_authority` and each capability as an active delegable grant (the
`staff_authority_plan` ceiling; Python and the invitation row guard). Acceptance
re-validates that ceiling against the inviter's CURRENT grants in the same transaction:
all held → the grants are written with the membership (`capabilities_outcome=applied`);
otherwise the membership is created with no grants (`dropped`), never a partial role
(INV-STAFF-INVITATION-ROLE-001). Proposals carry the same optional fields; a phone-only
proposal is approved with `delivery=link` and the approval response returns the link once.

## Staff authority freshness and passkey approval (ADR 0023)

`staff.invite`, `staff.manage_authority` and `staff.manage_membership` require a recent
authentication (≤ 5 min, `enforce_step_up`): a stale session gets
`403 reauthentication_required`. `staff_manage_authority` and `staff_invitation_create`
also accept `X-RE-Action-Proof`, a single-use passkey approval of exactly that change
obtained through `POST /auth/native/sessions/current/webauthn/action-options` and
`.../action-proofs` (router `api/staff_action_proofs.py`; canonical bindings in
`application/staff_action_proofs.py`). The command recomputes the binding from its own
validated input and consumes the proof in its own transaction
(`request_cmd.consume_webauthn_action_proof`); failures are `403 action_proof_mismatch`
or `403 action_proof_invalid`, and the audit records the proof id and credential hash
(INV-STAFF-ACTION-PROOF-001).

Platform scope (ADR 0024, migration `0047_platform_action_proofs`): on the control plane,
`POST /auth/native/sessions/current/webauthn/platform-action-options` and
`.../platform-action-proofs` (router `api/platform_action_proofs.py`, binding
`application/platform_action_proofs.py`) approve kind `platform.account_invite` — the
`platform_account_invitation_create` body without provenance, no organization.
`platform_account_invitation_create` requires a recent authentication or that proof
(`X-RE-Action-Proof`), consumed by `request_platform.consume_webauthn_action_proof` in the
invitation transaction; the proof row records the invitation it approved. The optional
`recipient_phone_e164` is stored immutably and returned by create/get/list
(INV-PLATFORM-ACTION-PROOF-001). Every WebAuthn ceremony uses the relying party that the
deployment allowlist maps to the browser origin (`X-RE-WebAuthn-Origin` or `Origin`,
setting `REQUEST_ENGINE_WEBAUTHN_ORIGINS`; INV-WEBAUTHN-ORIGIN-RP-001).

`POST /v1/staff/invitations/{invitation_id}:preview` lets the authenticated native
recipient review the organization display name and invitation expiry using the
same proof, without creating membership or grants. It rejects tenant/query
selectors and returns an advisory, no-store projection; acceptance independently
revalidates current proof and authority.

## Staff invitation proposals (ADR 0019)

`POST /v1/staff/invitation-proposals` (`staff_invitation_proposal_create`, tool
`staff_invitation_propose`, audience `operator`) lets an AGENT or HUMAN holding the
operational `staff.propose_invitation` capability record an inert pending proposal
(email, optional display name/note, provenance). It grants, stages and sends nothing.
`GET /v1/staff/invitation-proposals?status=pending` (`staff_invitation_proposal_list`)
is the owner's approvals inbox under HUMAN `staff.read`; it projects the proposer's
kind and agent display name. `GET .../{proposal_id}` serves `staff.read` holders and
a proposer reading its own proposal (others get 404). `:approve` / `:reject` require
current HUMAN `staff.invite`, recent administrative authentication, `expected_revision`
and `Idempotency-Key`; approval creates the invitation through the same write path as
`staff_invitation_create` in one transaction. PostgreSQL enforces tenant RLS, one
pending proposal per email, the proposer gate and a HUMAN-manager decision guard.
Initial controller policy `tenant-controller-v8` adds delegable
`staff.propose_invitation` so controllers can grant it to agents.
Initial controller policy `tenant-controller-v9` (migration `0044`) adds the fifteen
delegable operational front-desk capabilities (queue setup, live queue and triage,
service start/complete, attendance/arrival estimate and `organization.manage_profile`)
listed in `docs/architecture/initial-controller-policy.md`; existing roots adopt it
only through platform-approved controller policy adoption.
Initial controller policy `tenant-controller-v10` (migration
`0003_tenant_controller_v10`) is v9 plus delegable operational
`appointments.annotate` (Booking appointment notes).
Current initial controller policy `tenant-controller-v13` (migration `0022_tenant_controller_v13`) is v12 plus the T2/T3 grants `identity_exchange.subject_lookup`, `identity_exchange.subject_consent` (the patient's own platform profile, adapter `adapters/db/subject_profiles.py`) and `parties.issue_intake_link` (one-time cédula/insurance form, adapter `adapters/db/party_intake_links.py`); see `docs/architecture/third-party-identity.md` §T2+T3.
Initial controller policy `tenant-controller-v12` (migration
`0019_tenant_controller_v12`, owner decisions 2026-11-10) is v11 plus 6 delegable
third-party authority capabilities: `channels.attest_inbound_contact` (the patient
agent attests the sender instead of holding the operator override),
`parties.manage_representations` (staff register a minor's guardian, HUMAN-only),
`parties.authorize_representative` / `parties.read_own_representations` (the holder
authorizes another person from their own number, ≤ 90 days, revocable; adapter
`adapters/db/holder_representations.py`) and the HUMAN-staff follow-up of unanswered
third-party requests (Requests). New organizations select it; v1-v11 roots reach it
only through platform-approved adoption. See `docs/architecture/third-party-identity.md`
§T0+T1.
Initial controller policy `tenant-controller-v11` (migration
`0017_tenant_controller_v11`, owner decision 2026-11-10) is v10 plus 44 delegable
routine-staff capabilities: Party corrections (`parties.rename`,
`parties.rollback_identity`, contact/document corrections, revisions, relationships),
the waitlist and third-party-consent commands the assistant uses for an attested
holder, floor work (service pause/resume/read, resource activity, queue history),
live-capacity configuration, own admin contact and `identity.binding.read`. New
organizations select it and existing v1-v10 roots reach it only through the same
platform-approved adoption. `tests/architecture/test_owner_authority_coverage.py`
fails when a new tenant capability is neither in the owner's authority nor in a
documented exclusion.

## Self-service business owner accounts (ADR 0021)

A HUMAN platform Principal holding `organization.provision` invites a future
business owner through the private control plane
(`platform_account_invitation_create|list|get|revoke` under
`/v1/platform/account-invitations`; reads use `platform.organization.read`). The
code is shown once (`delivery=shared_code`, for WhatsApp) or emailed after commit
(`delivery=email`, typed 503 when no mailer is composed); PostgreSQL keeps only its
digest. The invitee calls the public, rate-limited `account_invitation_enroll`
(`POST /v1/account-invitations:enroll`) with the code and the login and password
they choose, which creates their native identity and one
`account.organization.create` entitlement (default limit 1, at most 10). That
entitlement is not tenant or platform authority and is never part of
`ActorContext`. With a native session the owner reads it through
`self_account_get` (`GET /v1/me/account`) and creates organizations they control
through `self_organization_create` (`POST /v1/me/organizations`, Idempotency-Key,
entitlement row lock, current initial controller policy, defaults
`America/Santo_Domingo` / `es-DO` / `DOP`). The issuing platform Principal stays
root provenance only. Schema: migration `0006_self_service_accounts`; guarantee
`INV-SELF-SERVICE-ACCOUNT-001`.

## Passkey-first enrollment for invited owners and staff (ADR 0026)

`api/passkey_enrollment.py` lets the holder of an invitation create their native
identity with a passkey and **no password**. Both pairs are public, rate-limited as
authentication attempts and bound to the invitation proof:

- owner: `account_invitation_passkey_options` → `account_invitation_enroll_passkey`
  (`POST /v1/account-invitations:passkey-options`, `:enroll-passkey`); completion is
  one transaction with invitation acceptance and the entitlement;
- staff: `staff_invitation_passkey_options` → `staff_invitation_enroll_passkey`
  (`POST /v1/staff/invitations:passkey-options`, `:enroll-passkey`); completion only
  creates the identity, and `staff_invitation_accept` still consumes the invitation.

The WebAuthn ceremony itself is platform mechanics
(`platform/security/native_passkey_enrollment.py`); tenancy owns which proof admits
it and what completion means. The password routes remain the fallback. Schema:
migration `0049_passkey_first_enrollment`; guarantee
`INV-PASSKEY-FIRST-ENROLLMENT-001`.

## Signing in on a new device with a WhatsApp code (ADR 0027)

Not tenancy-owned (platform mechanics: `platform/security/native_sign_in_code.py`,
`entrypoints/http/native_sign_in_code.py`, worker
`platform/security/native_auth_whatsapp_delivery.py`), but it bounds what tenancy
commands accept: a session opened with a code (`authentication_assurance =
out_of_band`) is never a recent proof, so every `staff.*` command guarded by
`enforce_step_up`, staff and owner invitations and passkey management answer
`reauthentication_required` until a passkey steps the session up or signs an action
proof. It cannot create an organization (`create_self_service_organization` needs a
credential-anchored session) nor accept a staff invitation. A passkey registered from
such a session cannot sign action proofs before `action_proofs_from`. Schema: migration
`0050_whatsapp_sign_in_code`; guarantees `INV-SIGN-IN-CODE-001`,
`INV-SIGN-IN-CODE-SESSION-001`, `INV-SIGN-IN-CODE-PASSKEY-COOLDOWN-001`.

## Staff administration reads

`GET /v1/staff/members/{membership_id}/history` (`staff_history_list`) exposes
bounded administrative actor/time/command/revision history under current HUMAN
`staff.read`, without arbitrary audit payload, reasons, credentials or contact
data. It projects existing durable facts, creates no new event or privilege,
and validates cursor ownership in the same tenant/member snapshot. See
`docs/architecture/staff-membership-history.md` for pagination, privacy and proof.

Tenant-local staff display labels are updated through `staff_profile_update`
(`PATCH /v1/staff/members/{membership_id}/profile`) and projected by the existing
`staff_list` / `staff_get` reads. The profile revision is independent from
membership and authority revisions; missing profiles remain unnamed. See
`docs/architecture/staff-member-profiles.md` for the capability, privacy,
literal-search, transaction, replay and narrow PostgreSQL privilege contract.

`GET /v1/staff/members` (`staff_list`) accepts optional membership `status`
(`invited`, `active`, `suspended`, `revoked`). Tenancy owns this resource Query
under existing current HUMAN `staff.read` authority. The filter is applied in
the same tenant-authorized SQL statement before UUID ordering and the bounded
limit; it does not narrow the organization-wide `staff_overview_get` counts.
No idempotency key, revision, authoritative lock, external connection, audit
write or tool projection is introduced. Invalid transport statuses receive 422;
revoked read authority still receives 403, and foreign rows remain invisible.
The admin projection forwards the filter to this API, preserves it across page
links and starts at page one when the selected filter changes. This additive
Query evolution preserves tenant opacity, current-authority rechecks and the
existing distinction between membership state and effective access.

`GET /v1/me/organizations` (`self_organization_list`) discovers only the
authenticated HUMAN subject's active organization memberships before tenant
selection. It rejects tenant/subject selectors and recovery-restricted sessions;
it never grants tenant authority. See
`docs/architecture/self-organization-discovery.md` for the authentication,
pagination, database privilege and API-only admin projection contract.

`GET /v1/staff/overview` summarizes membership lifecycle counts for the current
tenant under `staff.read`. `POST /v1/staff/members/{membership_id}/authority:plan`
is a revision-bound, read-only preview under query capability
`staff.plan_authority`; existing `staff.manage_authority` grants remain accepted
for that narrower preview. The plan returns only target grants inside the
caller's current delegable ceiling, reports requested capabilities outside that
ceiling as blocked, and never writes authority, audit, or idempotency state. The
authoritative `PUT .../authority` command independently revalidates its revision,
ceiling, controller continuity, and tenant state while holding its normal locks.
Replacement preserves target grants outside the caller's ceiling. Its controller
guard evaluates the actual post-replacement authority, including those preserved
grants. `assignable` describes ceiling compliance only; `can_apply` also requires
current apply authority and no revealable lifecycle/self/controller blocker.
Planning permission alone never implies permission to execute the command.

The planner's controller projection uses
`request_read.staff_controller_is_effective(principal_id)`. It derives the tenant
and HUMAN planner from trusted transaction context, rechecks active membership
and planning/managing authority, and reveals no foreign controller. The internal
two-argument controller predicate is not executable by the application role.

Native staff invitation, authority replacement and membership transition commands
also revalidate current manager authority before returning completed idempotency
receipts. The original receipt does not grant continued access after withdrawal.
See `docs/architecture/staff-command-replay-authority.md` for trusted actor ceilings,
ordered locks, compatible migration and concurrent replay/revocation semantics.

Platform owner/invitation reads, closed admin query filters, bounded lookahead
pagination and replay-safe native account provisioning are documented in
`docs/architecture/platform-administration-read-and-provision.md`. Account
provisioning never implies tenant membership or grants. Current native actor
posture is validated before provisioning receipts are returned.

Channel-attested possession (E5, migration 0011): `parties_register` with
`X-RE-Inbound-Contact` (and any attested Booking command) calls
`request_engine.attest_inbound_contact_possession`, which records `channel_attested`
possession of a WhatsApp number only for its single own holder and lets it lapse after
180 days without an attested command; a lapsed possession is never refreshed or moved.

Current initial controller policy `tenant-controller-v15` (migration `0027_tenant_controller_v15`) is v14 plus Queue's turn grants `queue.join`, `queue.status`, `queue.leave`, `queue.read_own`, `queue.arrive` and `queue.configure_policy` (see `docs/architecture/queue-turns.md`). v14 (migration `0025_tenant_controller_v14`) is v13 plus Booking's `appointments.change_subject` («esta cita es de otra persona», HUMAN staff only) and the closure-offer grants `appointments.closure_offers_start`, `appointments.closure_offers_read` and `appointments.closure_offers_manage` (T4; see `docs/architecture/closure-offers.md`). Existing roots reach it only through platform-approved adoption.
