# 0027 — Passwordless product: sign in on a new device with a one-time code sent to WhatsApp

Status: Accepted (2026-11-14), by explicit product-owner decision: the product is
passwordless only. Signing in is the device passkey or, on a new device, a one-time code
sent to the person's WhatsApp number and typed on the web page. Email delivery stays off
for now (the ADR 0026 email recovery remains in the code, dormant). Users are not
technical and forget passwords. Amends ADR 0026 §7 («WhatsApp is never a recovery factor»)
and its rejected alternative «SMS/WhatsApp code as recovery», within the limits below.
Implemented by migration `0050_whatsapp_sign_in_code`. Acceptance is not a deployment
certification.

## Context

Owners and staff invited by chat have the digits of their E.164 phone number as login
handle (for example `18294458366`, request-engine-app `apps/bff/src/routes/join.ts`
`usernameOf`). Their passkey is normally synced (Google/Apple), but a person on a borrowed
laptop, a new phone without the same account, or with a lost phone has no way in without a
password or a verified email. ADR 0026 rejected WhatsApp codes because number takeover is
common in the Dominican Republic; that risk is real and is the reason for decisions 4–6.

Sources (read 2026-11-14; V = read, I = inferred): NIST SP 800-63B-4 §3.1.3 (out-of-band
authenticators; PSTN/messaging delivery is a «restricted» authenticator whose risk must be
offered with alternatives and notification) (V for the restriction, I for WhatsApp, which
is not PSTN but shares the takeover risk); OWASP Authentication and MFA cheat sheets: same
answer for existing/missing accounts, rate limits, short-lived single-use codes, attempt
limits (V); the industry delays already cited in ADR 0026 (Google 7 days, Apple 1 hour,
Microsoft 30 days for sensitive changes from a new factor) (V).

## Decision

1. **Start (`POST /auth/native/sign-in-code:start`, `nativeSignInCodeStart`).** Body
   `{login_handle}`. Always `202` with an empty `no-store` body; `422` only for a malformed
   body; `503 native_sign_in_code_unavailable` when the deployment has no code key. When the
   handle is an active native identity with an 8–15 digit handle, PostgreSQL
   (`request_auth.start_native_sign_in_code`) opens a challenge: 5 minutes, 5 attempts,
   single use; a new challenge supersedes the open one and cancels its pending delivery.
   Per identity: one per 30 seconds and six per hour, silently ignored beyond that, on top of
   the existing authentication admission budget (`platform/http/request_budget.py`, all
   `POST /auth/native/*`). Identities bound to the platform plane (Platform Owners) never get
   a code: ADR 0026 kept their password + recovery codes.
2. **The code is never stored.** The delivery worker mints six digits from the OS CSPRNG
   immediately before sending, stores `HMAC-SHA256(key, "request-engine.native-sign-in-code.v1\n"
   handle "\n" code)` under the delivery fence (`activate_native_sign_in_code`) and sends the
   code from memory. The key is a deployment secret (≥ 32 bytes) the database never sees:
   `REQUEST_ENGINE_NATIVE_SIGN_IN_CODE_KEY` in the API, the control plane and the worker (same
   value). A database reader cannot brute-force the 10⁶ codes offline. A retry withdraws the
   previous digest and mints a new code (dedupe key `auth.sign_in_code:<delivery>:<generation>`),
   so an ambiguous attempt never leaves two valid codes; a closed challenge or a lost fence
   sends nothing. The delivery row cannot hold a `code` key (CHECK).
3. **Delivery through the existing webhook transport.** Same Communications
   `CommunicationDeliveryProvider` (managed webhook configuration over
   `REQUEST_ENGINE_WEBHOOK_BASE_URL` / `REQUEST_ENGINE_WEBHOOK_AUTH_HEADER`, behind the outbound
   fence) as tenant notices, with a new `scope: "platform"`: `organization_id` and
   `recipient.contact_point_id` are `null`, `template_key` is the purpose, `render_context`
   holds the values. There is no CommunicationTask and no signed outcome callback: a 2xx
   answer is `accepted`, a 2xx `{"status":"failed"}` is a definite failure (recorded, not
   retried), a transport error is retried (2 s base, 30 s cap) inside the five minutes.
   Latency: the worker stream polls every 0.5 s when idle (`WorkerRuntimeConfig.idle_sleep`),
   so no NOTIFY was added.
4. **Session (`POST /auth/native/sessions:sign-in-code`, `nativeSessionCreateWithSignInCode`).**
   Body `{login_handle, code}`. `201` with the password-session fields plus
   `authentication_methods: ["sign_in_code"]`, `authentication_assurance: "out_of_band"`,
   `user_verified: false`, `native_identity_id`. Every failure is the same `401`; failures are
   committed and the fifth ends the challenge. The session is anchored to the consumed
   challenge (third anchor on `native_sessions`), so it cannot create organizations or accept
   staff invitations (both need a credential anchor) — those happen with a passkey.
5. **Honest security: a code never changes authority.** `out_of_band` satisfies no step-up
   requirement and is never a recent proof: `require_recent_authentication` refuses it, the
   session is reported `freshness_eligible = false` (no freshness basis for every guard), and
   the PostgreSQL passkey-management functions use the same rule
   (`request_auth.native_session_freshness_eligible`). Staff/platform authority, staff and
   owner invitations, passkey rename/removal, recovery addresses/codes therefore answer
   `403 reauthentication_required` until the session steps up with a passkey (or presents an
   action proof). Verified: before this ADR a *fresh* password session also counted as recent
   for `staff.*` (ADR 0023 allowed «a ≤ 5 min proof» of any credential); that is unchanged for
   passwords — only the code is excluded.
6. **A passkey added from a code session waits.** When the registering session proved only
   the code, `request_auth.register_session_webauthn_credential` sets
   `webauthn_credentials.action_proofs_from = now + REQUEST_ENGINE_NATIVE_RECOVERY_COOLDOWN_HOURS`
   (the ADR 0026 setting, default 24 h, also when the identity had no other passkey). Until
   then PostgreSQL refuses it in `finalize_webauthn_action_proof` and `finalize_webauthn_step_up`,
   and a session signed in with it is not freshness-eligible unless re-proven by another
   credential. It is exposed as `action_proofs_from` in the passkey list (ADR 0025) and the
   registration response, and `auth.passkey_added` (values `passkey_name`, `added_at`,
   `action_proofs_from`, no secrets) is queued to the same number. Rationale: whoever steals the
   WhatsApp can read and do daily work for at most the session, but cannot change who has
   authority, cannot remove the owner's passkey and cannot make their new passkey approve
   anything for a day.
7. **Email off in development.** In `compose.dev.yaml` the SMTP host and sender of the
   control plane and the worker are `${RE_DEV_MAIL_ENABLED:+mailpit}` /
   `${RE_DEV_MAIL_ENABLED:+request-engine-dev@example.invalid}`: empty by default, so there
   is no bootstrap SMTP and the ADR 0026 email routes stay mounted but deliver nothing
   (unless an operator configured managed SMTP in the platform panel). Re-enable with
   `RE_DEV_MAIL_ENABLED=true` in the stack env file and recreate `control-plane` and
   `worker`; the only possible destination stays the in-network Mailpit sink.

## Consequences

- A person can sign in on any device with only their phone. The WhatsApp number becomes a
  sign-in factor for ordinary work; it is still never enough to change authority.
- Whoever controls the number (SIM swap, WhatsApp takeover) can read the business and do
  daily work during a session, and the «new access» notice goes to that same number. The
  limits above contain the damage; they do not prevent the read access.
- Channels must accept `scope: "platform"` deliveries without an organization (today it
  answers `organization_required`); until it does, codes are sent and refused (`failed`).

## Not done

- No retention worker for challenges and deliveries (rows stay; they hold no secret).
- No per-origin (IP) limit beyond the shared authentication budget; the per-identity limit is
  in PostgreSQL.
- No notification by any channel other than the same WhatsApp number.
- Sign-in codes on the control plane and API share the same identity authority rows; there is
  no device binding of the code (deliberate: the new device is the point).
- Password re-authentication (`sessions:reauth`) does not apply to code sessions.

## Rejected alternatives

- Store the code encrypted for the worker: needs a key in both places anyway and keeps a
  decryptable secret at rest; minting in the worker stores nothing.
- Let the code session count as recent for five minutes: makes number takeover equal to
  owner authority.
- A code session that is «recovery restricted» like ADR 0026: blocks ordinary daily work for
  a person who merely changed device.
