"""Canonical staff actions a passkey can approve (ADR 0023).

The same functions build the binding when the approval ceremony starts and when the
command recomputes it from its own validated input, so a proof can only match the
exact change the approver saw. Raises ``ValueError`` for invalid input.
"""

from collections.abc import Iterable
from uuid import UUID

from request_engine.modules.tenancy.application.commands.staff_invitations import (
    InvitationDeliveryChannel,
    normalize_invitation_email,
)
from request_engine.modules.tenancy.application.staff_authority import (
    MAX_STAFF_CAPABILITIES,
    validate_staff_capabilities,
)
from request_engine.platform.public_contacts import normalize_public_contact_value
from request_engine.platform.security.action_proof import ActionBinding, ActionValue
from request_engine.platform.security.context import ActorContext

STAFF_MANAGE_AUTHORITY_ACTION = "staff.manage_authority"
STAFF_INVITE_ACTION = "staff.invite"
MAX_INTENDED_CAPABILITIES = MAX_STAFF_CAPABILITIES


def normalize_recipient_phone(value: str | None) -> str | None:
    if value is None:
        return None
    return normalize_public_contact_value("phone", value)


def normalize_intended_capabilities(values: Iterable[str]) -> tuple[str, ...]:
    capabilities = tuple(values)
    if len(capabilities) > MAX_INTENDED_CAPABILITIES:
        raise ValueError(f"at most {MAX_INTENDED_CAPABILITIES} intended capabilities")
    return validate_staff_capabilities(capabilities)


def manage_authority_binding(
    actor: ActorContext,
    *,
    membership_id: UUID,
    expected_authority_revision: int,
    desired_capabilities: Iterable[str],
) -> ActionBinding:
    if expected_authority_revision <= 0:
        raise ValueError("expected_authority_revision must be positive")
    fields: dict[str, ActionValue] = {
        "membership_id": str(membership_id),
        "expected_authority_revision": expected_authority_revision,
        "desired_capabilities": list(validate_staff_capabilities(tuple(desired_capabilities))),
    }
    return ActionBinding(
        actor.organization_id, actor.principal_id, STAFF_MANAGE_AUTHORITY_ACTION, fields
    )


def invite_binding(
    actor: ActorContext,
    *,
    email: str | None,
    recipient_phone_e164: str | None,
    delivery: InvitationDeliveryChannel,
    expires_in_hours: int,
    provenance_reference: str,
    intended_capabilities: Iterable[str],
) -> ActionBinding:
    if email is None and delivery != "link":
        raise ValueError("email is required unless delivery is link")
    fields: dict[str, ActionValue] = {
        "email": None if email is None else normalize_invitation_email(email),
        "recipient_phone_e164": normalize_recipient_phone(recipient_phone_e164),
        "delivery": delivery,
        "expires_in_hours": expires_in_hours,
        "provenance_reference": provenance_reference.strip(),
        "intended_capabilities": list(normalize_intended_capabilities(intended_capabilities)),
    }
    return ActionBinding(actor.organization_id, actor.principal_id, STAFF_INVITE_ACTION, fields)
