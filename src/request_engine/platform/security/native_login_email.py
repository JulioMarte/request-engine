"""Optional login email: a second name for password sign-in only (ADR 0029).

The login handle stays what it is (phone digits for ``/alta`` and ``/unirme`` accounts, which
the WhatsApp sign-in code of ADR 0027 needs). A native identity may also carry one unique
login email that password sign-in accepts in place of the handle. It is never verified and
never a recovery factor. PostgreSQL (``request_auth.attach_native_login_email``) attaches it
only in the transaction that created the identity or its first password; the caller rolls
that whole transaction back on any outcome other than ``attached``.
"""

from __future__ import annotations

import unicodedata
from enum import StrEnum

MAX_LOGIN_EMAIL_LENGTH = 254


class LoginEmailInvalid(ValueError):
    """Not one plausible mailbox (422 ``login_email_invalid``)."""


class LoginEmailUnavailable(RuntimeError):
    """Another identity already uses it as login email or login handle (409)."""


class LoginEmailNotAllowed(RuntimeError):
    """Platform Owner identities (platform-bound) never get a login email (403)."""


class LoginEmailSource(StrEnum):
    IDENTITY_ENROLLMENT = "identity_enrollment"
    INVITATION_ENROLLMENT = "invitation_enrollment"
    PASSWORD_SET = "password_set"


class LoginEmailAttachOutcome(StrEnum):
    ATTACHED = "attached"
    UNAVAILABLE = "unavailable"
    NOT_ALLOWED = "not_allowed"
    INVALID = "invalid"


def normalize_login_email(value: str) -> str:
    """Trim and case-fold; one ``@``, non-empty parts, a dot in the domain, no whitespace."""

    normalized = value.strip().casefold()
    if not normalized or len(normalized) > MAX_LOGIN_EMAIL_LENGTH:
        raise LoginEmailInvalid("login email must contain 1 to 254 characters")
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in normalized):
        raise LoginEmailInvalid("login email must not contain spaces or control characters")
    if normalized.count("@") != 1:
        raise LoginEmailInvalid("login email must contain exactly one @")
    local, domain = normalized.split("@")
    if not local or not domain or "." not in domain:
        raise LoginEmailInvalid("login email must look like name@domain.tld")
    return normalized


def raise_for_attach_outcome(value: object) -> None:
    """Raise the typed failure for anything but ``attached`` (inside the transaction)."""

    outcome = LoginEmailAttachOutcome(str(value))
    if outcome is LoginEmailAttachOutcome.ATTACHED:
        return
    if outcome is LoginEmailAttachOutcome.UNAVAILABLE:
        raise LoginEmailUnavailable("login email is unavailable")
    if outcome is LoginEmailAttachOutcome.NOT_ALLOWED:
        raise LoginEmailNotAllowed("this account cannot have a login email")
    raise LoginEmailInvalid("login email was rejected")


__all__ = [
    "MAX_LOGIN_EMAIL_LENGTH",
    "LoginEmailAttachOutcome",
    "LoginEmailInvalid",
    "LoginEmailNotAllowed",
    "LoginEmailSource",
    "LoginEmailUnavailable",
    "normalize_login_email",
    "raise_for_attach_outcome",
]
