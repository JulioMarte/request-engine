# 0026 — Passkey-first enrollment without a password; recovery by email that ends in a passkey

Status: Accepted (2026-11-13), by explicit product-owner decision after a live test with a
real, non-technical business owner: «Los usuarios no son tech savvy. Conocen contraseñas,
pero siempre las olvidan. Usar el PIN/patrón/Face ID del dispositivo es ideal para ellos.
Configurar códigos de seguridad es demasiado. Pueden usar correo electrónico para
restablecer la cuenta.» Amends ADR 0014 §5.7 (recovery codes), ADR 0017 (optional
passkeys), ADR 0021 (owner self-enrollment), ADR 0023 (staff invitations) and ADR 0025
(lock-out guard). Implemented by migration `0049_passkey_first_enrollment`. Acceptance is
not a deployment certification.

## Context

Owners (`/alta`, account invitation) and staff (`/unirme`, staff invitation) arrive from a
WhatsApp link on Android, iPhone or a laptop. Until now both had to choose a password
(`account_invitation_enroll`, `nativeIdentityEnroll`) before they could add a passkey.

Research (sources read on 2026-11-13; V = read on the page, I = inferred):

- NIST SP 800-63B-4 §4.2 (https://pages.nist.gov/800-63-4/sp800-63b.html): recovery
  methods are saved recovery codes, issued recovery codes, recovery contacts or repeated
  proofing (V). A code issued to an email address is valid at most 24 hours (V) and, alone,
  is enough only where no second factor is required (AAL1; AAL2 needs two codes by
  different methods or a code plus a bound authenticator) (V). Every account recovery SHALL
  notify the subscriber (V; §4.6). Appendix B: syncable authenticators are acceptable up to
  AAL2, and the sync provider's own account recovery is a named threat whose mitigation is
  notification (V).
- FIDO Alliance / Passkey Central design guidelines
  (https://www.passkeycentral.org/design-guidelines/optional-patterns/,
  https://www.passkeycentral.org/design-user-journeys/optional-patterns/new-account-creation-with-a-passkey,
  https://www.passkeycentral.org/design-user-journeys/optional-patterns/create-passkey-after-account-recovery-due-to-forgotten-password):
  create the passkey during account creation and again as the outcome of recovery (V);
  wording «fingerprint, face, or screen lock», with the note that «screen lock» was an
  unfamiliar term for many consumers (V) — so we name PIN and pattern explicitly (I); the
  passkey is saved in the credential manager and available on the person's other devices
  (V); no guidance for a lost device beyond «sign in another way» (V).
- OWASP Forgot Password and Authentication cheat sheets
  (https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html,
  https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html): the same
  answer for existing and missing accounts, rate limits, single-use expiring tokens, no
  account change until the token is presented, invalidate sessions, tell the user it
  happened, do not log the user in automatically (V); account recovery is high-risk
  activity that warrants re-authentication for sensitive changes (V). Mail scanners that
  pre-open links consume naive magic links (V, vendor documentation:
  https://supabase.com/docs/guides/troubleshooting/pkce-flow-errors-cannot-parse-response-or-zgotmplz-in-magic-link-emails-433665).
- Industry delays: Google blocks sensitive actions for 7 days from a newly added device or
  factor (V, https://support.google.com/accounts/answer/7162782); Microsoft waits 30 days
  to remove a verification method (V, https://support.microsoft.com/help/4057241); Apple
  delays sensitive changes 1 hour away from familiar places (V,
  https://support.apple.com/en-us/120340); WhatsApp waits 7 days to reset two-step
  verification without email and lets a verified email reset it (V,
  https://faq.whatsapp.com/1082491466048496/). No standard mandates a cool-down and none
  of the sources uses 24 hours: 24 h is our choice (I).

## Decision

1. **Passkey-first enrollment, password optional.** Two public ceremonies, each bound to
   the invitation proof and to nothing else (no session exists yet):
   - `POST /v1/account-invitations:passkey-options` → `:enroll-passkey`
     (`account_invitation_passkey_options`, `account_invitation_enroll_passkey`);
   - `POST /v1/staff/invitations:passkey-options` → `:enroll-passkey`
     (`staff_invitation_passkey_options`, `staff_invitation_enroll_passkey`).

   Options: user verification required, discoverable credential, no attachment
   restriction, relying party of the reported origin (ADR 0024), WebAuthn user name = the
   login handle, plus an opaque **enrollment handle** (five minutes, single use; a new
   request replaces it). Only digests of the handle, the challenge and the invitation
   proof are stored (`native_passkey_enrollments`). Completion verifies the attestation in
   Python and then runs ONE PostgreSQL function: identity **without a password**, passkey
   (name, RP), `registered` fact and a session (`webauthn`, phishing-resistant,
   user-verified). For the owner path the same function accepts the invitation and grants
   the entitlement exactly as `enroll_account_invitation` does; two simultaneous
   completions serialize on the invitation row and the loser gets
   `account_invitation_invalid`. For the staff path the invitation only **admits** identity
   creation; it is consumed by `staff_invitation_accept` with the returned session, as
   today (acceptance is a tenant command with its own locks and role re-validation; it is
   not merged into identity creation). The password routes stay as the fallback for
   devices without WebAuthn. Both new pairs share the authentication admission budget.
2. **A passkey is an accepted authentication path.** `lock_credentialed_native_identity`
   and `principal_is_effective_tenant_controller` now accept an active password OR an
   active passkey, which is what INV-CONTROLLER-CONTINUITY-001 already said. Without this a
   passkey-only owner could neither create a business nor count as its controller. The
   platform plane is unchanged: a Platform Owner still needs a password and recovery codes.
3. **Recovery email at enrollment.** Both `:enroll-passkey` bodies accept an optional
   `recovery_email`. It is validated before anything is written, stored unverified after
   the account exists, and a verification message is sent outside the transaction
   (`recovery_email_status`). Only a verified address can restore the account. Adding,
   listing and removing addresses later use the existing routes (recent authentication,
   audited in `native_recovery_address_facts`).
4. **Recovery by email ends in a new passkey.** `POST /auth/native/recovery:start` takes
   exactly one of `login_handle` or `email` and always answers `202` with an empty body. A
   worker emails a single-use proof valid **15 minutes** (was 30) to the verified address.
   The proof is **not a session**: it admits `recovery:passkey-options` and then
   `recovery:passkey` (or the existing `password:recover`) and nothing else. Opening the
   link consumes nothing (the proof is spent only by the completing POST, so mail scanners
   are harmless). `recovery:passkey` is one transaction: proof consumed, passkey
   registered, every earlier session ended, identity `recovery_restricted`, immutable
   `recovery_started` fact with method `email_passkey`, and a session signed in with the
   new passkey. Existing passkeys and the password are kept (a lost phone still needs its
   screen lock; the person removes it afterwards).

   Deviation from the request, on purpose: «the link opens a recovery session» is
   implemented as «the link carries a proof that can only register a credential».
   `native_sessions` requires an anchoring credential (`…_initial_authenticator_check`),
   which a person who lost everything does not have, and a bearer that can do exactly one
   thing is easier to reason about as a proof than as a session. Also against OWASP's «do
   not log the user in automatically»: the session is issued only after the person proves
   a brand-new, user-verified passkey, and it is restricted.
5. **Cool-down (setting, default 24 h).** `REQUEST_ENGINE_NATIVE_RECOVERY_COOLDOWN_HOURS`
   (0–720). After a recovery that arrived through a delivered proof (`email_passkey`, and
   the older `delivered_recovery_proof` so the password path cannot be used to skip it),
   recovery cannot be completed before `last_recovered_at + cool-down`, whatever credential
   is presented: `403 recovery_cooldown_active`. PostgreSQL enforces it inside
   `complete_native_recovery*` (which now take the cool-down; NULL or out of range fails
   closed). While restricted, everything that already answered
   `recovery_completion_required` stays refused: staff authority and invitations, owner
   invitations, organization creation, recovery addresses, recovery codes, passkey
   rename/removal. Ordinary work (appointments, queue, messages) continues. Offline
   recovery codes are not delayed. Why 24 h: email alone is the weakest recovery NIST
   allows; one day is long enough for the owner to see the notice on WhatsApp and short
   enough that a small business is not paralysed (industry uses 1 hour to 30 days).
6. **Notification is exposed, not sent.** The engine never talks to WhatsApp. The durable
   «account recovered» fact is the `native_identity_recovery_facts` row; the completing
   response returns `recovery_fact_id`, `native_identity_id`, `login_handle`,
   `recovered_at` and `restricted_until`, and `recovery-readiness` exposes
   `last_recovered_at`, `last_recovery_method` and `cooldown_until`. The app (which makes
   the completing call through its BFF) notifies the owner's WhatsApp number.
7. **WhatsApp is never a recovery factor.** Number takeover is common in the DR; the number
   is a login handle and a notification destination only.
8. **Recovery codes are optional.** They keep working and are never required or suggested
   as a step for tenant owners and staff. (Platform Owner setup still issues them.)
9. **Lock-out guard kept, not relaxed.** ADR 0025 §6 stays: the last passkey of an account
   without a password cannot be removed, **with or without** a verified recovery email. The
   request asked the guard to «consider» the email; relaxing it would let a person hold an
   identity with no credential at all, which is not an effective controller
   (INV-CONTROLLER-CONTINUITY-001) and would lock a non-technical owner out for the whole
   cool-down. To replace the only passkey, add the new device first. `recovery-readiness`
   reports `has_password` and `verified_recovery_addresses` so the app can nudge.

## Recommendation for this product

Synced passkeys (Google Password Manager, iCloud Keychain) are the first line: a new
phone signed into the same Google/Apple account already has the passkey (I: we cannot see
whether a passkey is synced beyond the `synced` flag). Ask for the email at sign-up,
optional but strongly suggested. In-business recovery remains the human path: an owner or
admin re-invites a staff member; the platform owner re-invites an owner (both already
passkey-approved). Email recovery covers the person with no colleague to ask.

## Consequences

- A person can own and run a business having never typed a password.
- An identity created this way has no password: `sessions:reauth` (password) does not apply
  to it; re-authentication is passkey step-up. Addendum (ADR 0028, 2026-11-15): the person
  may later add an optional password with `POST /auth/native/password:set`, only from a
  recent passkey session.
- A recovered account works at once for daily tasks and cannot change who has authority
  for a day. An attacker who controls the mailbox can still read the business for that day
  — the notification is what catches it.
- A re-invited person keeps their old identity unless the business removes it; re-invite
  creates access for a NEW login handle or the same person signs in to the existing one.

## Not done

- No recovery notice by email from the engine (NIST asks for a notification; today it
  depends on the app sending WhatsApp). The recovery email text is still the generic
  English «A recovery proof was requested…».
- No device binding of the emailed link (the page that opens it may be on another device;
  this is deliberate: the lost phone is the usual case).
- The staff path does not consume the invitation atomically with identity creation.
- An email verified by several identities recovers only the most recently verified one.
- No retention worker for `native_passkey_enrollments` (rows older than a day are deleted
  opportunistically when a new ceremony starts).
- The cool-down has no exemption for a credential that existed before the recovery.

## Rejected alternatives

- **Email one-time code typed by the user as the sign-in itself**: phishable, and it would
  make the mailbox a permanent second login.
- **SMS/WhatsApp code as recovery**: takeover of the number is the common attack here.
- **Forcing recovery codes or a password as a backup**: the owner's test showed people do
  not keep them.
- **A credential-less recovery session**: needs relaxing the session anchoring CHECK.
- **Removing the last passkey when a verified email exists**: see decision 9.
