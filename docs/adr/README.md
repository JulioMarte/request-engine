# Architecture Decision Records

ADRs capture durable, hard-to-reverse architectural decisions. They explain **why** a constraint exists; canonical domain/transaction documents remain authoritative for detailed invariants and protocols.

Use an ADR when changing module boundaries, Python/PostgreSQL ownership, deployment/migration strategy, cross-module contracts, security/isolation posture, or another decision future maintainers are likely to question.

Format:

```text
# NNNN — Title
Status: Proposed | Accepted | Superseded

## Context
## Decision
## Consequences
## Rejected alternatives
```

Do not create ADRs for ordinary implementation choices that are easy to reverse.

Current records:

- `0001-modular-monolith.md`
- `0002-smart-postgresql-boundary.md`
- `0003-module-first-python-layout.md`
- `0004-agent-knowledge-system.md`
- `0005-capability-first-product-core.md`
- `0006-durable-transactional-communications.md`
- `0007-minimal-booking-capacity-model.md`
- `0008-tenant-rls-runtime-isolation.md`
- `0009-v3-database-contract-convergence.md`
- `0010-reservation-access-delivery-boundary.md` — proposed boundary to be accepted only after the ReservationAccess implementation and evidence prove it.
- `0011-cross-tenant-identity-and-shared-capacity.md` — proposed post-freeze direction; not part of the V3 baseline.
- `0012-contextual-resource-location-supply.md` — accepted post-V3 Resource-at-Location/contextual booking-supply architecture, proven by PR #75 exact-head CI and integrated into `development` on 2026-08-22.
- `0013-identity-security-decision-gates.md` — accepted D1–D6 security decision gates for identity recovery, secret delivery, linking, continuity, topology serialization and operational acceptance.
- `0014-instance-claim-platform-owner-trust-root.md` — accepted self-hosted Instance claim/Platform Owner trust root; supersedes the CLI-first bootstrap assumption while preserving ADR 0013 recovery, continuity and serialization guarantees.
- `0015-platform-configuration-secrets-recovery.md` — accepted self-hosted configuration/secret-store boundary: OpenBao reference backend, provider-neutral secret contract and an OpenBao-independent offline Platform Owner recovery path.
- `0016-existing-controller-policy-adoption.md` — accepted; implementation in progress: manifest-bounded dual-consent governance for existing tenant roots; preserves ordinary delegation/self-upgrade guarantees and forbids automatic/backfill grants.
- `0017-optional-passkeys-administrative-authentication.md` — accepted product-owner evolution: optional passkeys for claim and recent password or WebAuthn proof for administrative confirmation; implementation and evidence in progress.
- `0018-mcp-tool-gateway.md` — accepted (2026-10-19, product-owner request): stateless MCP Streamable HTTP adapter on the tenant runtime that projects explicitly tool-marked owner operations from the caller's current authorized catalog and executes them by re-entering the same API; no second execution path or LLM runtime.
- `0019-agent-proposed-staff-invitations.md` — accepted product-owner request (2026-10-19): agents propose staff invitations under operational `staff.propose_invitation`; only a recently authenticated HUMAN `staff.invite` manager approves or rejects; controller policy v8.
- `0020-external-ui-client-and-change-feed.md` — accepted product-owner request (2026-10-22): the user interface is the external `request-engine-app` client (BFF holds tokens, no browser CORS); the Jinja console retires at parity; `GET /v1/changes/stream` is an invalidation-only SSE change feed with a `pg_snapshot` cursor.
- `0021-self-service-business-owner-accounts.md` — accepted product-owner request (2026-10-25), only within the change adding migration `0006_self_service_accounts`: a platform `organization.provision` holder invites a business owner (one-time shared code or email); the owner enrolls their own native identity and receives a bounded `account.organization.create` entitlement (neither tenant nor platform authority) to create organizations they control through `POST /v1/me/organizations`.
- `0022-business-location-catalog-media.md` — proposed (2026-11-05), not implemented: Catalog-owned media (photos, videos, PDF spec sheets) for organizations, locations and offerings; compares engine-owned S3-compatible object storage behind an `ObjectStore` port (recommended) with a bounded PostgreSQL `bytea` stopgap; signed-URL/authorized reads, JSON-only MCP results and WhatsApp-compatible limits; storage, upload/read paths, scanning and retention left as numbered owner decisions.
- `0023-action-bound-passkey-approval-for-staff-authority.md` — accepted product-owner request (2026-11-13): staff authority commands require recent authentication; `staff_manage_authority` / `staff_invitation_create` accept a single-use passkey proof that signs the exact action and is consumed in the same transaction; invitations by phone with a role applied (or wholly dropped) at acceptance; migrations `0045`/`0046`.
- `0024-platform-action-proofs-and-multi-origin-webauthn.md` — accepted product-owner request (2026-11-13): platform-scope action proofs (`platform.account_invite`, no organization) consumed by `platform_account_invitation_create`, which now requires recent authentication or a proof; optional immutable invitee phone; WebAuthn relying party derived from the browser origin through an explicit allowlist; migration `0047`.
- `0025-self-service-passkeys-several-devices.md` — accepted product-owner request (2026-11-13): any user verification (fingerprint, face or device PIN) and any authenticator kind; several passkeys per person with a name and the relying party recorded per credential; allow-lists filtered by the ceremony RP; self-service list/rename/revoke under the bearer session with five-minute freshness, a last-passkey lock-out guard and append-only facts; migration `0048`.
- `0026-passkey-first-enrollment-and-email-recovery.md` — accepted product-owner decision (2026-11-13): invited owners and staff create their identity with a passkey and no password through a ceremony bound to the invitation proof; a passkey is an accepted authentication path for credentialed identities and tenant controllers; optional verified recovery email; recovery by email ends in a new passkey (15-minute single-use proof, never a session), restricts the account and cannot be completed before a cool-down (default 24 h); recovery codes optional; last-passkey guard kept; migration `0049`.
- `0027-passwordless-sign-in-with-whatsapp-code.md` — accepted product-owner decision (2026-11-14): passwordless product; on a new device a six-digit code sent to the person's WhatsApp (their phone-digit login handle) opens a session; neutral start, 5 minutes / 5 attempts / single use, per-account limits, the code minted by the worker and stored only as an HMAC digest; platform-scope webhook delivery (`auth.sign_in_code`, `auth.passkey_added`); the `out_of_band` session is never a recent proof and a passkey added from it cannot approve actions for the cool-down; email delivery off in development; migration `0050`.
- `0028-optional-password-from-a-recent-passkey.md` — accepted product-owner decision (2026-11-15): a password stays optional; `POST /auth/native/password:set` (`nativePasswordSetCurrent`) creates the first password of a passkey-only identity only from a recent (5 min) user-verified, non-waiting passkey proof — never from a WhatsApp-code, password or recovery session, never during `recovery_restricted`, `409 password_already_set` otherwise; append-only `password_added` fact and platform WhatsApp notice `auth.password_added`; migration `0051`.
- `0030-complete-arrival-order-queue.md` — accepted product-owner decision (2026-11-14): the complete arrival-order queue — `attendance_mode` per service (arrival-only offers no times, `409 offering_is_arrival_only`), sessions (tandas) with numbering per (queue, day, session), turns for later days within `advance_days`, turns for another person by the appointments' representation rule and by the desk (`queue_turn_issue`), the day-before notice with «no» = leave, reported delays, closed days releasing turns with a notice, «ya llegué» with today's appointment, per-session metrics and day availability; owner policy `tenant-controller-v20`; migrations `0053`, `0054`.
- `0029-login-email-alias.md` — accepted product-owner decision (2026-11-15): «correo y contraseña» first again without changing the login handle (the WhatsApp code needs the phone digits); an optional, unique, unverified **login email** per native identity set on `account_invitation_enroll`, `nativeIdentityEnroll` or `nativePasswordSetCurrent` in the same transaction (`422 login_email_invalid`, `409 login_email_unavailable` with nothing written, `403 login_email_not_allowed` for Platform Owners), accepted only by password sign-in/rotation (handle first, then email), shown in recovery-readiness, never a recovery factor; migration `0052`.
