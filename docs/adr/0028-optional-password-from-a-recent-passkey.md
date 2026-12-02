# 0028 — Optional password, created only from a recent passkey session

Status: Accepted (2026-11-15), by explicit product-owner decision: signing in stays
passkey-first («huella») with the WhatsApp code of ADR 0027, but a **password must remain an
option**. Amends ADR 0026 («identity without a password») and ADR 0027 («passwordless
product») only by adding this optional path. Implemented by migration
`0051_native_password_set`. Acceptance is not a deployment certification.

## Context

Accounts created by passkey-first enrollment (ADR 0026: owner invitations, staff invitations)
have no password. The only password route that exists after enrollment is rotation
(`PUT /auth/native/password`, `nativePasswordRotate`), and it needs the current password, so a
person who wants a password as a second way in (a shared computer without their passkey, a
browser that does not sync passkeys) had no way to create one.

The risk that shaped ADR 0027 applies here too: WhatsApp number takeover is common. A
password is a persistent credential that survives the session; if a WhatsApp-code session
could create it, whoever stole the number would keep a permanent way in after the owner
recovers the phone.

## Decision

1. **Route.** `POST /auth/native/password:set`, `operationId` `nativePasswordSetCurrent`,
   bearer = the native session (the identity is taken only from the bearer). Body
   `{"new_password": "..."}` (extra fields refused). `201` with `{"credential_id": uuid}` and
   `Cache-Control: no-store`. Mounted on the tenant runtime and on the control plane, like the
   other `/auth/native/*` routes; counted in the shared authentication admission budget
   (`platform/http/request_budget.py`: every `POST /auth/native/*`, 429 `request_rate_exceeded`
   / 503 `request_capacity_exceeded`).
2. **Only from a recent passkey.** The session's last proof must be a user-verified passkey
   (`authentication_assurance = phishing_resistant`, `user_verified`), not recovery-derived,
   freshness-eligible (ADR 0027: never a passkey still in its waiting period) and at most five
   minutes old (`REAUTHENTICATION_WINDOW`, the ADR 0013/0023 window). A WhatsApp-code session
   (`out_of_band`) or a password session is **never** accepted; a code session that has stepped
   up with the person's own (non-waiting) passkey is a genuine passkey proof and is accepted.
   Python checks it with `require_phishing_resistant_authentication`; PostgreSQL
   (`request_auth.set_native_password_from_session`) re-checks every condition under the
   identity lock. Rationale: the passkey lives on the person's device and cannot be phished or
   stolen with the number; a code proves only the number, a password proves only knowledge of
   the password the account does not have yet.
3. **Only the first password.** An identity that already has an active password answers
   `409 password_already_set`; changing it stays `PUT /auth/native/password` (current
   password required). Two simultaneous requests serialize on the identity row; the loser gets
   the 409 (the partial unique index `native_credentials_one_active_password_uq` stays the
   structural backstop).
4. **Never during an unfinished recovery.** An identity in `recovery_restricted` (ADR 0026 §5)
   is refused like the other credential changes (`403 recovery_completion_required`).
5. **Same password policy and hashing** as enrollment and rotation: at least 12 characters and
   at most 1024 UTF-8 bytes (`422 password_policy_violation`), Argon2id via `hash_password` in
   `run_password_work`. The password is never logged, never stored outside its verifier and
   never copied into facts or deliveries.
6. **Adding is not taking away.** No session is revoked and the session epoch does not change.
7. **Audit.** Append-only `native_credential_facts` row `password_added` with the session that
   added it (no verifier).
8. **«New access method» notice.** When the login handle is 8–15 digits, the same transaction
   queues a platform WhatsApp delivery with purpose / `template_key` `auth.password_added` to
   `+<login_handle>`, through the ADR 0027 transport, with exactly the `auth.passkey_added`
   shape: `scope: "platform"`, `organization_id` and `recipient.contact_point_id` `null`,
   dedupe key `auth.password_added:<delivery id>:<generation>`, valid 24 hours.
   `render_context` (as handed to channels): `added_at` (UTC, `YYYY-MM-DDTHH:MM:SSZ`), plus
   the transport's own `purpose` (`"auth.password_added"`) and `scope` (`"platform"`). No
   secret. Suggested text for channels: «Se agregó una contraseña a tu cuenta el {added_at}.
   Si no fuiste tú, entra con tu huella y avísanos.»

### Errors

| Status | `error.code` | When |
|---|---|---|
| 401 | `credential_invalid` (opaque native 401) | missing/invalid/revoked/expired bearer |
| 403 | `phishing_resistant_auth_required` | code (`out_of_band`), password or recovery session |
| 403 | `recent_authentication_required` | passkey proof older than 5 minutes, or a passkey still in its waiting period |
| 403 | `recovery_completion_required` | identity is `recovery_restricted` |
| 409 | `password_already_set` | the identity already has an active password |
| 422 | `password_policy_violation` | password too short / too long / not valid UTF-8 |
| 422 | `validation_failed` | malformed body or extra fields |
| 429 / 503 | `request_rate_exceeded` / `request_capacity_exceeded` | shared authentication admission budget |

After success `GET /auth/native/sessions/current/recovery-readiness` reports
`has_password: true` and `POST /auth/native/sessions` accepts the login handle (the phone
digits) with the new password. Not an idempotency-key operation: after an ambiguous answer,
read `has_password` before retrying (a repeat answers 409).

## Consequences

- The password is a genuine second way in that does not depend on the phone or on a synced
  passkey, chosen by the person, never required.
- A password session is single-factor; ADR 0023/0027 rules for it are unchanged (a fresh
  password still counts as a recent proof for `staff.*`). Only a recent passkey could create
  it, so number takeover still cannot reach that state.

## Not done

- No route to remove a password (a person who wants to drop it cannot yet).
- No notice by any channel other than the WhatsApp number; email handles get no notice (they
  have no WhatsApp destination), only the fact row.
- Channels (request-engine-app) must add the `auth.password_added` template; until it renders
  it, channels may refuse the delivery and the engine records it as `failed` (no retry).
- The five-minute staleness is proven over HTTP with the API clock moved forward; the
  PostgreSQL backstop's own five-minute check has no direct test (PostgreSQL time cannot be
  moved without bypassing the session guard trigger).

## Rejected alternatives

- Allow it from a code session: makes WhatsApp takeover a permanent credential.
- Allow it from any recent session (as rotation of an existing password does with the current
  password): a password session cannot exist for an identity without a password, and a code
  session must not qualify; so «any recent session» reduces to «recent passkey» anyway.
- Revoke the other sessions as rotation does: rotation replaces a possibly leaked secret;
  adding a credential leaks nothing, and signing the person out of their phone is hostile.
