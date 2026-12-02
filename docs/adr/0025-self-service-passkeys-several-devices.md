# 0025 — Self-service passkeys: any device, any user verification, several per person

Status: Accepted (2026-11-13), by explicit product-owner request: «permitir que se use el
dispositivo con huella digital o el PIN del Android, y que me permita tener varios passkeys
de diferentes dispositivos dentro de una cuenta». Extends ADR 0014 §5.5 / ADR 0017
(WebAuthn ceremonies) and ADR 0024 (relying party per browser origin). Implemented by
migration `0048_passkey_self_service`. Acceptance is not a deployment certification.

## Context

People sign in and approve changes (ADR 0023/0024) with a passkey. The owner asked that
(a) the phone's PIN or pattern count as well as a fingerprint, and (b) one account hold
passkeys from several devices — phone, computer, a security key — that the person can see,
name and remove without help.

What already held before this ADR (verified, not changed):

- `userVerification` is `required` in every ceremony. WebAuthn satisfies it with ANY user
  verification the authenticator performs: fingerprint, face, or the device
  PIN/pattern/password. The relying party only receives the UV flag, never the method, so
  Request Engine cannot and does not demand biometrics.
- No `authenticatorAttachment` was ever sent: platform authenticators and cross-platform
  ones (security keys; a phone used through the QR/hybrid flow) are all accepted.
- `residentKey` is `required` because sign-in is usernameless (discoverable). A security
  key must support discoverable credentials (every FIDO2 key does; U2F-only keys do not).
- Registration already allowed several credentials per identity: `excludeCredentials`
  only stops the SAME authenticator from registering twice. Login, step-up and action
  proofs resolve the presented credential among all active credentials of the identity.

Gaps: no way for the person to list, rename or remove passkeys; no name per passkey; and
(known gap from ADR 0024) allow-lists offered credentials of the other browser origin's RP.

## Decision

1. **The RP is recorded per credential.** `webauthn_credentials.rp_id` is set by every new
   registration from the RP its signed client origin maps to (never from the reported
   origin). Rows created before `0048` stay NULL and are read as the deployment's default
   RP (`localhost` on the dev stack); the migration does not invent an RP it cannot know.
   Credentials promoted by the one-time installation claim also stay NULL (default RP).
2. **Allow/exclude lists carry only the ceremony RP's credentials** (identity-bound
   authentication options, registration exclude list, tenant and platform action proofs).
   Usernameless login and step-up keep an empty allow-list. Verification is unchanged and
   already rejected another RP's credential through the RP-ID hash.
3. **Friendly name per credential** (1–64 trimmed characters, no control characters):
   optional `friendly_name` at registration, else derived from the User-Agent
   («Android · Chrome», «iPhone · Safari», «Windows · Edge»), editable afterwards.
4. **Self-service routes** under `/auth/native/sessions/current/webauthn/credentials`
   (runtime and control plane): `GET` (list: id, name, RP, created, last used, synced,
   signed-in-with, revocable), `PATCH /{id}` (rename, 204) and `DELETE /{id}` (revoke,
   200 `{current_session_revoked}`). The bearer session is the only selector; another
   person's credential is `404 passkey_not_found`.
5. **Freshness**: rename and revoke need a credential proof (password or passkey) of at
   most five minutes and never a recovery session — `403 reauthentication_required`, the
   same code the app's re-authentication dialog already handles (ADR 0023). PostgreSQL
   re-checks it inside the writing function.
6. **Lock-out guard**: PostgreSQL refuses to revoke the last active passkey of an identity
   without an active password (`409 passkey_last_credential`). The decision runs under the
   identity row lock (`FOR UPDATE`), which registration also takes, so concurrent revokes
   cannot both pass.
7. **Sessions on revoke**: sessions that signed in with that passkey end, and so do other
   sessions of the identity proven by a passkey through step-up (the step-up credential is
   not recorded, so they are treated conservatively). The acting session survives unless
   it signed in with that passkey.
8. **Audit**: `webauthn_credential_facts` (append-only, private): registered / renamed /
   revoked with the acting session.

## Consequences

- A person may hold any number of passkeys; each works only on its own browser domain
  (the app explains this). Removing a lost phone from the computer signs the phone out.
- A passkey-only person always keeps at least one passkey; to replace the last one they add
  the new device first.
- Not done: the setup/claim credential does not record its RP; the WebAuthn user name shown
  by some passkey pickers is still the technical `native-<uuid>` (unchanged); no per-RP
  credential import across domains (WebAuthn does not allow it).

## Addendum 2026-11-14 — naming an unknown passkey at sign-in

Old test accounts left passkeys in people's password managers, and the browser kept offering
them. A usernameless sign-in (`POST /auth/native/webauthn/sessions` without `login_handle`)
whose challenge is valid but whose credential is not registered here (never, or revoked) now
answers `401 passkey_unknown` instead of `credential_invalid`, so the page can call the WebAuthn
Signal API (`PublicKeyCredential.signalUnknownCredential`) and the manager drops that passkey.

It reveals nothing new: only the holder of a passkey knows its random credential id. Everything
else stays opaque (`credential_invalid`): a login handle given (an unknown handle must look like
any failure), and an expired, replayed or foreign challenge — so a good passkey is never
reported for deletion because a ceremony expired. No session is issued in any case. Proof:
`tests/e2e/test_native_webauthn_login_http.py::test_usernameless_login_names_an_unknown_passkey_only_with_a_valid_challenge`.
