from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final, Protocol

from request_engine.platform.security.assurance import AuthenticationAssurance
from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.context import ActorContext
from request_engine.platform.security.operation_risk import OperationRiskClass


class AuthenticationFreshnessContext(Protocol):
    @property
    def authentication_assurance(self) -> AuthenticationAssurance | None: ...

    @property
    def user_verified(self) -> bool: ...

    @property
    def recovery_derived(self) -> bool: ...

    @property
    def recovery_restricted(self) -> bool: ...

    @property
    def authenticated_at(self) -> datetime | None: ...


REAUTHENTICATION_WINDOW: Final[timedelta] = timedelta(minutes=5)


class ReauthenticationRequired(PermissionError):
    """Raised when an operation needs a more recent credential proof."""


class PhishingResistantAuthenticationRequired(PermissionError):
    """Raised when an operation needs a phishing-resistant HUMAN proof."""


class RecentAuthenticationRequired(PermissionError):
    """Raised when a strong proof exists but is older than the freshness window."""


class RecoveryCompletionRequired(PermissionError):
    """Raised when account recovery must be completed before sensitive authority use."""


def require_recent_authentication(
    actor: AuthenticationFreshnessContext,
    *,
    now: datetime,
    window: timedelta = REAUTHENTICATION_WINDOW,
) -> None:
    """Fail closed unless the actor proved its credential inside ``window``.

    ADR 0013 accepts a reauthentication proof of at most five minutes. An absent
    or timezone-naive ``authenticated_at`` is treated as stale.
    """

    if actor.recovery_restricted or actor.recovery_derived:
        raise RecoveryCompletionRequired(
            "complete account recovery and sign in before using sensitive authority"
        )
    # ADR 0027: a WhatsApp code proves control of a phone number, not of a credential; it is
    # never a recent proof (confirm with a passkey first).
    if actor.authentication_assurance is AuthenticationAssurance.OUT_OF_BAND:
        raise ReauthenticationRequired("recent reauthentication is required")
    authenticated_at = actor.authenticated_at
    if authenticated_at is None or authenticated_at.tzinfo is None:
        raise ReauthenticationRequired("recent reauthentication is required")
    if now - authenticated_at > window:
        raise ReauthenticationRequired("recent reauthentication is required")


def require_phishing_resistant_authentication(
    actor: AuthenticationFreshnessContext,
    *,
    now: datetime,
    window: timedelta = REAUTHENTICATION_WINDOW,
) -> None:
    """Fail closed unless the actor holds a recent phishing-resistant proof.

    This is the reusable guard for sensitive platform operations (owner/admin
    changes, secret rotation, provider activation). It distinguishes the two
    failure classes the plan requires:

    - insufficient assurance (including any recovery-derived session, which is
      never phishing-resistant) -> ``PhishingResistantAuthenticationRequired``;
    - sufficient assurance that is too old -> ``RecentAuthenticationRequired``.

    The evidence comes only from the trusted actor context, never from the
    request. It is not SMTP-, P7- or Platform-Owner-specific.
    """

    if actor.recovery_restricted:
        raise RecoveryCompletionRequired(
            "complete account recovery before using sensitive authority"
        )
    if actor.recovery_derived or (
        actor.authentication_assurance is not AuthenticationAssurance.PHISHING_RESISTANT
        or not actor.user_verified
    ):
        raise PhishingResistantAuthenticationRequired(
            "recent phishing-resistant authentication is required"
        )
    authenticated_at = actor.authenticated_at
    if authenticated_at is None or authenticated_at.tzinfo is None:
        raise RecentAuthenticationRequired("recent strong authentication is required")
    if now - authenticated_at > window:
        raise RecentAuthenticationRequired("recent strong authentication is required")


def require_recent_admin_authentication(
    actor: AuthenticationFreshnessContext,
    *,
    now: datetime,
    window: timedelta = REAUTHENTICATION_WINDOW,
) -> None:
    """Require a recent normal credential proof for admin actions (ADR 0017).

    Password proof is accepted without claiming MFA or phishing resistance.
    Recovery evidence cannot authorize this path, even after its restriction ends.
    """
    if actor.recovery_restricted or actor.recovery_derived:
        raise RecoveryCompletionRequired(
            "complete account recovery and sign in before using sensitive authority"
        )
    if actor.authentication_assurance not in {
        AuthenticationAssurance.SINGLE_FACTOR,
        AuthenticationAssurance.MFA,
        AuthenticationAssurance.PHISHING_RESISTANT,
    } or (
        actor.authentication_assurance is AuthenticationAssurance.PHISHING_RESISTANT
        and not actor.user_verified
    ):
        raise RecentAuthenticationRequired("recent authentication is required")
    authenticated_at = actor.authenticated_at
    if (
        authenticated_at is None
        or authenticated_at.tzinfo is None
        or now.tzinfo is None
        or authenticated_at > now
        or now - authenticated_at > window
    ):
        raise RecentAuthenticationRequired("recent authentication is required")


def recovery_safe_capabilities(
    capabilities: frozenset[str],
    *,
    recovery_restricted: bool,
) -> frozenset[str]:
    """Temporarily fence authority-changing capabilities during account recovery.

    This does not mutate standing grants. It shapes only the request-local effective
    actor after authentication, preserving ordinary reads and non-authority product
    operations while preventing recovery from becoming an authority-change bypass.
    """

    if not recovery_restricted:
        return capabilities
    return frozenset(
        capability
        for capability in capabilities
        if (
            (definition := capability_definition(capability)) is None
            or definition.effective_risk_class is not OperationRiskClass.AUTHORITY_CHANGE
        )
    )


def enforce_step_up(
    actor: ActorContext,
    capability_key: str,
    *,
    now: datetime,
    window: timedelta = REAUTHENTICATION_WINDOW,
) -> None:
    """Apply registry-declared reauthentication freshness for one capability.

    Enforcement is driven by ``CapabilityDefinition.requires_recent_authentication``
    so a step-up operation cannot silently drift from its declared policy. A
    capability without the flag (or an unknown capability) is not gated here.
    """

    definition = capability_definition(capability_key)
    if definition is not None and definition.requires_recent_authentication:
        require_recent_authentication(actor, now=now, window=window)
