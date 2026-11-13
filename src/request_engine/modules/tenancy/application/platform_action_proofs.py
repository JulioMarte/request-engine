"""Canonical platform actions a passkey can approve (ADR 0024).

Platform scope: no organization; the principal is the Platform Principal. The same
function builds the binding when the approval ceremony starts and when
``platform_account_invitation_create`` recomputes it from its own validated command, so a
proof matches only the exact invitation the approver saw. ``provenance_reference`` is
deliberately outside the digest (free text the client may annotate after approval).
Raises ``ValueError`` for invalid input.
"""

from uuid import UUID

from request_engine.modules.tenancy.application.commands.account_invitations import (
    normalize_account_phone,
)
from request_engine.modules.tenancy.domain.account_entitlement import (
    MAX_ORGANIZATIONS_PER_INVITATION,
    AccountInvitationDelivery,
    normalize_account_email,
)
from request_engine.platform.security.action_proof import ActionBinding, ActionValue

PLATFORM_ACCOUNT_INVITE_ACTION = "platform.account_invite"


def account_invite_binding(
    principal_id: UUID,
    *,
    delivery: AccountInvitationDelivery,
    email: str | None,
    recipient_phone_e164: str | None,
    max_organizations: int,
    expires_in_hours: int,
) -> ActionBinding:
    if (delivery is AccountInvitationDelivery.EMAIL) != (email is not None):
        raise ValueError("email is required for email delivery and forbidden otherwise")
    if not 1 <= max_organizations <= MAX_ORGANIZATIONS_PER_INVITATION:
        raise ValueError("max_organizations must be between 1 and 10")
    if not 1 <= expires_in_hours <= 168:
        raise ValueError("expires_in_hours must be between 1 and 168")
    fields: dict[str, ActionValue] = {
        "delivery": delivery.value,
        "email": None if email is None else normalize_account_email(email),
        "recipient_phone_e164": normalize_account_phone(recipient_phone_e164),
        "max_organizations": max_organizations,
        "expires_in_hours": expires_in_hours,
    }
    return ActionBinding(None, principal_id, PLATFORM_ACCOUNT_INVITE_ACTION, fields)
