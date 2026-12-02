# 0029 — Optional login email: a second name for password sign-in

Status: Accepted (2026-11-15), by explicit product-owner decision: account setup goes back to
«correo y contraseña» first, then the passkey («huella»), then more devices. Existing accounts
keep working unchanged. Amends ADR 0021 (invitation enrollment), ADR 0026 and ADR 0028 only by
adding an optional field. Implemented by migration `0052_native_login_email`. Acceptance is not
a deployment certification.

## Context

The login handle cannot become the email. The WhatsApp sign-in code (ADR 0027) only works when
the handle is the phone digits (8–15 digits), and every account created through `/alta` and
`/unirme` uses those digits as its handle. Changing the handle would break the code path and
every existing account.

The product has no mail server switched on, so an email cannot be verified, and ADR 0026 already
owns «recovery by verified email» as a separate, verified factor.

## Decision

1. **A second name, not a new identity key.** A native identity may carry at most one optional
   **login email**; one email belongs to at most one identity (`UNIQUE` in
   `request_engine.native_login_emails`). The login handle is unchanged and always keeps working.
2. **Where it can be set.** Optional `login_email` on
   - `POST /v1/account-invitations:enroll` (`account_invitation_enroll`, password path),
   - `POST /auth/native/identities` (`nativeIdentityEnroll`, the staff password path),
   - `POST /auth/native/password:set` (`nativePasswordSetCurrent`, ADR 0028: same guards, a
     passkey session of at most five minutes; this is how a passkey-only account adds
     «email and password»).
   It is attached in the **same transaction** as the identity (and, for invitations, the
   acceptance and the entitlement) or as the first password. PostgreSQL
   (`request_auth.attach_native_login_email`) refuses to attach it anywhere else: the identity
   row, or the `password_added` fact, must have been written by the current transaction or one
   of its subtransactions (`request_auth.native_written_in_current_transaction(xmin)`).
   Changing or removing the email is not offered yet.
3. **Validation (before any write).** Trimmed and case-folded (Python `str.casefold`), at most
   254 characters, exactly one `@`, non-empty local and domain parts, a dot in the domain, no
   whitespace and no Unicode control/format characters. Otherwise `422 login_email_invalid`.
   The table CHECK is the structural backstop of the same shape. An empty string is invalid,
   not «no email»: omit the field (or send `null`) for no email.
4. **Uniqueness.** Taken by another identity — as its login email **or as its login handle** —
   answers `409 login_email_unavailable` and writes nothing (no identity, the invitation stays
   pending, no entitlement, no password). Conversely, a new login handle that contains `@` and
   equals somebody's login email is refused by the trigger
   `native_identities_login_name_disjoint` (enrollment answers its usual «handle unavailable»:
   `409 native_identity_already_exists` / `account_login_unavailable`), so a handle can never
   shadow an alias. Both sides serialize on one transaction advisory lock of the name.
5. **Password sign-in only.** `POST /auth/native/sessions` (runtime and control plane) and
   password rotation (`PUT /auth/native/password`) accept the email in `login_handle`:
   `request_auth.read_native_password_credential_for_sign_in` resolves an exact login handle
   first and, only when no identity has that handle, the login email (case-folded). Every
   failure is the same `401 credential_invalid`, with the same work as an unknown handle (no
   password verification when nothing resolves; there is no dummy verify on this path, before
   or after this change). The alias is **never** accepted by the WhatsApp code (`/sign-in-code`,
   which keeps requiring the phone handle), passkey sign-in hints, recovery issuance
   (`read_native_password_credential`, unchanged and handle-only) or identity-link proofs.
6. **Platform Owners never get one.** An identity bound to a platform principal
   (`request_auth.native_identity_has_platform_binding`) is refused with
   `403 login_email_not_allowed` (password:set; the whole request, including the password, is
   rolled back), and the sign-in read never resolves an email to a platform-bound identity even
   if a row exists. On enrollment the identity is brand new, so this cannot occur there.
7. **Readiness.** `GET /auth/native/sessions/current/recovery-readiness` (both planes) adds
   `login_email: string | null`.
8. **Facts.** `native_login_email_facts` (private, global, append-only) records
   `login_email_set` with the email, the source (`identity_enrollment`,
   `invitation_enrollment`, `password_set`) and, for `password_set`, the session that added it.

## Trade-offs

- **Squatting and typos.** The email is not verified. Someone can claim another person's
  address first (that person then gets `409` and must use another address or the phone), and a
  typo is stored as typed. Accepted because the email grants nothing by itself: it only names an
  account whose password must still be proved, the phone handle always still works, and a
  stolen alias reveals no account data. The `409` does reveal that an address is in use, like
  the existing handle `409`; the shared authentication admission budget limits enumeration.
- **Not a recovery factor.** Recovery stays exactly as ADR 0026 (verified recovery email,
  recovery codes, passkey) and ADR 0027 (WhatsApp code). A login email is never used to send
  anything and never proves ownership of a mailbox.
- **Normalization.** Case-folding the whole address (including the local part) means
  `Ana@x.do` and `ana@x.do` are the same name. That matches how people type and how the handle
  already behaves.

## Consequences

- The app can collect «correo y contraseña» first, then register the passkey, then more devices.
- Existing accounts are unchanged; none has an alias until one is set.
- Proof: `tests/e2e/test_native_login_email_http.py` (PostgreSQL 18, both planes, definer
  backstop, two-connection race). Guarantee `INV-NATIVE-LOGIN-EMAIL-001`.
