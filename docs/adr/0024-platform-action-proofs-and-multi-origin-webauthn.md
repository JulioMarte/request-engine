# 0024 — Platform-scope action proofs and relying party per browser origin

Status: Accepted (2026-11-13), by explicit product-owner request (contract
`request-engine-app/docs/planes/dueno-de-plataforma-por-chat.md`, section «Motor»). Extends
ADR 0023 (action-bound passkey approval) and ADR 0014 §5.5 / ADR 0017 (WebAuthn ceremonies).
Implemented by migration `0047_platform_action_proofs`. Acceptance is not a deployment
certification.

Why a new ADR instead of an ADR 0023 amendment: it takes two decisions ADR 0023 did not
cover and that are hard to reverse independently — a second authority *plane* for action
proofs (no organization, Platform Principal, control-plane login) and a change to how
*every* WebAuthn ceremony (setup, registration, login, step-up, action proofs) selects its
relying party.

## Context

The platform owner will invite business owners from WhatsApp: the assistant prepares
"invite +1 809 … as owner of a new business" and the owner approves it on `/aprobar` with a
passkey. That command, `platform_account_invitation_create` (control plane, capability
`organization.provision`, HUMAN only), had no recent-authentication gate and could not
carry an ADR 0023 proof, whose binding, table and consumer all assumed a tenant.

The app is also served from more than one real origin at once (`http://localhost:5173`
and the test tunnel `https://citas-test.quisqueyatech.com`, later the production domain).
A deployment had exactly one `webauthn_rp_id`; a passkey is bound to its RP ID, so a
single RP cannot serve both a `localhost` page and a `quisqueyatech.com` page.

## Decision

1. **Platform-scope action proofs.** `ActionBinding.organization_id` is optional and the
   scope is tied to the kind: `platform.*` kinds have no organization, every other kind has
   one (Python `ActionBinding` and the table CHECK `webauthn_action_proofs_scope_check`).
   The first platform kind is `platform.account_invite`, owned by tenancy; its digest covers
   the principal, the kind and the normalized create body: `delivery`, `email`,
   `recipient_phone_e164`, `max_organizations`, `expires_in_hours` — not
   `provenance_reference` (free annotation).
   - Routes (control plane only, platform actor resolution of the bearer, tenant selector
     refused): `POST /auth/native/sessions/current/webauthn/platform-action-options`
     (`nativeWebAuthnPlatformActionOptions`) and `…/platform-action-proofs`
     (`nativeWebAuthnPlatformActionProof`). The completion route finishes only platform
     ceremonies and the runtime `action-proofs` route only tenant ceremonies.
   - PostgreSQL: `request_auth.create_webauthn_platform_action_challenge` (runtime auth
     login) requires an active HUMAN Platform Principal with an active platform binding to
     the session identity; `request_platform.consume_webauthn_action_proof` (control login)
     matches principal and native session from the platform actor GUCs and refuses any
     proof with an organization. The tenant consumer is replaced to compare organizations
     with `IS DISTINCT FROM` and to refuse `platform.*` kinds, so a NULL organization can
     never satisfy it.
   - `platform_account_invitation_create` accepts `X-RE-Action-Proof`. Without it, the
     route now requires a credential proof ≤ 5 minutes old (`403 reauthentication_required`,
     `recovery_completion_required` for recovery sessions). With it, the proof is consumed
     in the same transaction, after `create_account_invitation` locked the Platform
     Principal; a mismatch (`403 action_proof_mismatch`) or invalid proof
     (`403 action_proof_invalid`) rolls the invitation back. An idempotent replay creates
     and consumes nothing. The consumed proof row records
     `platform_account_invitation_create:<invitation_id>` (its credential row gives the
     credential hash); the append-only invitation facts are unchanged.
2. **Invitee phone.** `AccountInvitationCreateBody.recipient_phone_e164` (optional,
   normalized to E.164 like public contacts) is stored in `account_invitations`, returned by
   create/get/list and is immutable (the control definer has column SELECT/INSERT, no
   UPDATE). It is display/sharing data, never an enrollment proof. It enters the idempotency
   intent only when present, so older replays keep their digest.
3. **Relying party per origin.** `WebAuthnPolicy.origin_rp_ids` is an explicit allowlist
   `origin → rp_id` (setting `REQUEST_ENGINE_WEBAUTHN_ORIGINS="origin=rp,origin=rp"`); the
   old `webauthn_allowed_origins` keep mapping to `webauthn_rp_id`, so existing
   configuration means exactly what it meant. Each mapping must be a bare lowercase origin
   (`https`, or `http` only for `localhost`) whose host is the RP ID or a subdomain of it.
   - Begin (setup registration, registration, login, step-up, tenant and platform action
     options): options are built for the RP of the reported origin — `X-RE-WebAuthn-Origin`
     (a BFF relaying the browser origin) or the browser `Origin` header; an unlisted origin
     is `403 webauthn_origin_not_allowed`; no origin keeps the default RP.
   - Complete: the reported origin is never trusted. The RP is re-derived from the origin
     inside the signed client data (must be allowlisted) and the authenticator's RP-ID hash
     must equal that RP. A passkey stays bound to the RP it was created for.

## Consequences

- The app can approve owner invitations with the same `/aprobar` flow; it must relay the
  browser origin in `X-RE-WebAuthn-Origin` when it calls through the BFF.
- Owner invitations from a session older than five minutes now need a step-up or a proof
  (clients retry the same body and `Idempotency-Key`).
- Credentials are not stored with their RP ID: `allowCredentials` may list passkeys of the
  other RP (the browser simply cannot use them). Filtering by RP needs a credential column
  and is a follow-up.
- Completion does not require the signed origin's RP to equal the RP the options were
  built for (the challenge row does not store it); security rests on the allowlist plus the
  signed origin/RP-hash check, which is the WebAuthn trust model.

## Rejected alternatives

- **Trust the RP ID chosen by the client**: an allowlisted origin → RP mapping is the only
  RP source.
- **One RP for all origins**: browsers refuse an RP ID that is not a registrable suffix of
  the page origin (`localhost` vs `quisqueyatech.com`).
- **Reuse the tenant consumer with a NULL organization**: SQL NULL comparison made that
  fragile; separate consumers per plane with explicit scope checks.
- **Organization-less proofs in the tenant table without a CHECK**: scope must be a
  database fact, not a convention.
