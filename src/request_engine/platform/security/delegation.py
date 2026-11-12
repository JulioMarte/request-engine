from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID


class DelegationResolutionError(RuntimeError):
    """Base class for typed delegated-authority resolution failures."""


class DelegationInvalid(DelegationResolutionError):
    pass


class DelegationForeign(DelegationInvalid):
    pass


class DelegationNotCurrent(DelegationInvalid):
    pass


class DelegationStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class DelegationSnapshot:
    delegation_id: UUID
    organization_id: UUID
    delegator_principal_id: UUID
    delegate_principal_id: UUID
    allowed_capabilities: frozenset[str]
    status: DelegationStatus
    not_before: datetime
    expires_at: datetime
    delegator_is_active_human: bool = False


class DelegationReader(Protocol):
    """Tenant-scoped reads; implementations must not cross organizations."""

    async def read_delegation(
        self, *, organization_id: UUID, delegation_id: UUID
    ) -> DelegationSnapshot | None: ...

    async def read_delegator_operational_capabilities(
        self, *, organization_id: UUID, principal_id: UUID
    ) -> frozenset[str]:
        """The delegator's CURRENT active operational grants (delegable or not).

        A HUMAN's delegation to the business AGENT lets that agent act for that same
        person; it is not a re-grant to another Principal, so the ``delegable`` flag
        (which governs granting authority to others) is not required. Revoking or
        replacing the person's grant removes it from every delegation at once.
        """
        ...


def resolve_delegated_capabilities(
    *,
    delegation: DelegationSnapshot,
    delegator_current: frozenset[str],
    now: datetime,
) -> frozenset[str]:
    """Resolve delegated authority by intersection; never union authority sources.

    The delegated execution mode replaces the agent's standing authority with
    the intersection of the delegation grant and the delegator's current
    operational authority. It must never be unioned with standing authority, and
    any failed precondition fails closed instead of falling back to standing
    authority. The AGENT Principal-kind ceiling (operational plane only) is
    already enforced where delegated capabilities are granted.
    """

    if delegation.status is not DelegationStatus.ACTIVE:
        raise DelegationNotCurrent("delegation is not active")
    if not (delegation.not_before <= now < delegation.expires_at):
        raise DelegationNotCurrent("delegation is outside its validity window")
    if not delegation.delegator_is_active_human:
        raise DelegationNotCurrent("the delegator is no longer an active HUMAN Principal")
    return delegation.allowed_capabilities & delegator_current
