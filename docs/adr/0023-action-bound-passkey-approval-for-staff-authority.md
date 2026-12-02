# 0023 — Action-bound passkey approval for staff authority changes

Status: Accepted (2026-11-13), by explicit product-owner request. Extends ADR 0019 (agent
proposals) and ADR 0017 (administrative reauthentication). Implemented by migrations
`0045_webauthn_action_proofs` and `0046_staff_invitation_phone_role`. Acceptance is not a
deployment certification.

## Context

Staff authority changes are now requested by chat (the WhatsApp assistant) and approved by
the owner with a passkey on a web page (`request-engine-app` `/aprobar`). The first app
version did a session step-up and then called `staff_manage_authority`. Two weaknesses:

1. the passkey signed a challenge bound only to the *session*, not to the change; anything
   holding the stepped-up session for five minutes could submit a different change;
2. `staff.manage_authority`, `staff.invite` and `staff.manage_membership` (all
   `AUTHORITY_CHANGE`) required no recent authentication at all; a stolen long-lived
   session could rewrite who works in the business.

Inviting a new person also required an email address and the invitation carried no role, so
an owner on WhatsApp could not say "invite +1 809 … as receptionist".

## Decision

1. **Recent authentication on staff authority.** `staff.invite`, `staff.manage_authority`
   and `staff.manage_membership` declare `requires_recent_authentication` in the capability
   registry and every route of those capabilities calls `enforce_step_up` (five-minute
   window, `ADR 0013`). A stale session gets `403 reauthentication_required`
   (`recovery_completion_required` for recovery sessions). Proposal approval/rejection keep
   ADR 0019's `require_recent_admin_authentication`. Membership status is included because
   activation/reactivation restores effective authority and suspension/revocation removes
   it; the profile route shares the capability and therefore the gate.
2. **Action-bound passkey proof (platform/security mechanics, tenancy semantics).**
   - `POST /auth/native/sessions/current/webauthn/action-options` (tenant header required and
     equal to `organization_id`) canonicalizes the action through the owning module
     (tenancy: `staff.manage_authority`, `staff.invite`), computes
     `action_digest = SHA256(canonical JSON {v, organization_id, principal_id, kind, action})`
     and issues a WebAuthn challenge `nonce(32) || action_digest(32)`, so the authenticator
     signs the action itself. The ceremony row (`webauthn_action_proofs`) binds session,
     native identity, organization, principal, kind and digest; TTL ≤ 120 s; one live
     ceremony per session.
   - `POST /auth/native/sessions/current/webauthn/action-proofs` verifies the assertion like
     step-up (same RP/origin policy, credential owned by the session identity, **user
     verification mandatory**), re-checks the digest embedded in the signed challenge, and in
     one `request_auth` transaction consumes the ceremony, refreshes the session's
     authentication time/assurance exactly like step-up, and stores only the SHA-256 of an
     opaque single-use proof (TTL ≤ 120 s).
   - `staff_manage_authority` and `staff_invitation_create` accept `X-RE-Action-Proof`. The
     command recomputes the digest from its own validated body and trusted actor context and
     calls `request_cmd.consume_webauthn_action_proof` inside the same transaction as the
     change, after the ordinary staff locks: the proof must be issued, unexpired, of the same
     organization, principal and native session, and of the same digest. A row lock makes a
     concurrent double use single-winner; a rolled-back change leaves the proof unconsumed.
     Failures are `403 action_proof_invalid` (unknown, used, expired, other
     principal/session/organization) or `403 action_proof_mismatch` (same owner, different
     action). A valid proof satisfies the freshness gate; an absent proof falls back to it.
     The audit details record `approval=action_proof`, the proof id and the SHA-256 of the
     WebAuthn credential id — never the proof.
   - Idempotent replays return the stored result without consuming a proof (they create no
     new effect and still pass the route freshness gate when no proof is presented).
3. **Invitation by phone with a role.** `staff_invitation_create` accepts `email` optional
   when `delivery=link`, `recipient_phone_e164` (E.164, normalized like public contacts) and
   `intended_capabilities` (≤ 512 since migration `0058_staff_capability_ceiling`, was 128; canonical tenant capabilities). Non-empty intended
   capabilities require the inviter to hold `staff.manage_authority` and to hold each
   capability as an active delegable tenant/operational grant (the `staff_authority_plan`
   ceiling); Python checks first and the invitation row guard re-checks in PostgreSQL. Email
   or phone is stored for display/delivery only; the acceptance proof remains the link.
   Agent proposals carry the same optional fields; a phone-only proposal is approved with
   `delivery=link` and the approval response returns the link once.
4. **Acceptance applies the role atomically.** `materialize_invited_staff` re-validates the
   intended capabilities against the inviter's *current* authority (still an active HUMAN
   member with `staff.invite`, as before, plus `staff.manage_authority` and each capability
   as an active delegable grant, locked `FOR SHARE`). If all still hold, the grants are
   inserted in the same transaction as the membership (non-delegable, `granted_by` = inviter,
   provenance `staff_invitation`) and the outcome is `applied`. If any does not, the
   membership is still created with **zero** capabilities and the outcome is `dropped`
   (never a partial role). Losing `staff.invite` itself keeps failing acceptance as before.

## Consequences

- The approval page signs exactly what it shows; a stolen session or a modified request
  cannot reuse the signature for another change, member, revision or organization.
- Clients must handle `reauthentication_required` on the team pages (prompt a passkey or
  password step-up and retry the same request and `Idempotency-Key`).
- New staff without an identity still enroll with a password today
  (`POST /auth/native/identities`, then sign in, then `:accept`); passwordless enrollment is
  a separate follow-up.
- `webauthn_action_proofs` has no retention job yet (rows are small, one per approval).

## Rejected alternatives

- **Session step-up only** (phase 1): proves presence, not consent to a specific change.
- **Fail closed on acceptance when the ceiling shrank**: leaves the invitee with a dead link
  they cannot fix; zero-capability membership grants nothing and an administrator can assign
  the role afterwards with `staff_manage_authority`.
- **Partial role on acceptance**: an unpredictable subset of a role is worse than none.
- **Generic action payloads in platform**: canonicalization is business knowledge; platform
  owns only digest, ceremony and consumption mechanics.
