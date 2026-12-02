"""Holder mode of the recall hold (F7g): the patient steps out from WhatsApp.

With ``X-RE-Inbound-Contact`` a recall hold or its release acts only on the turn of the
Party that currently possesses the sender's own number (holder authority E9, scopes
``queue.recall_hold`` / ``queue.release_recall_hold`` accepted by
``lock_inbound_contact_party_authority`` since migration 0031). A client-to-client
Representation does not reach it, nor does any operator override. The hold kinds are
restricted: «salgo un momento» (``until_time`` at most 180 minutes ahead) or «hasta que
yo escriba» (``until_customer_initiates``); an ``until_event`` hold belongs to staff.
"""

from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.adapters.db.subject_authority import (
    SubjectAuthorityEvidence,
    require_subject_authority,
)
from request_engine.modules.queue.application.commands.triage import RecallHoldCommand
from request_engine.modules.queue.application.errors import SubjectAuthorityRequired
from request_engine.modules.queue.application.triage_errors import HolderRecallHoldNotAllowed
from request_engine.modules.queue.contracts.triage import RecallHoldKind
from request_engine.platform.security.inbound_contact import InboundContact

HOLDER_MAX_STEP_OUT = timedelta(minutes=180)
HOLDER_HOLD_KINDS = frozenset({RecallHoldKind.UNTIL_TIME, RecallHoldKind.UNTIL_CUSTOMER_INITIATES})


def validate_holder_hold(command: RecallHoldCommand) -> None:
    if command.condition_kind not in HOLDER_HOLD_KINDS:
        raise HolderRecallHoldNotAllowed(command.queue_entry_id, "kind_not_allowed")
    if command.condition_kind is RecallHoldKind.UNTIL_TIME:
        until_at = command.until_at
        if until_at is not None and until_at.astimezone(UTC) > (
            datetime.now(UTC) + HOLDER_MAX_STEP_OUT
        ):
            raise HolderRecallHoldNotAllowed(command.queue_entry_id, "until_at_too_far")


def require_holder_releasable(entry_id: UUID, condition_kind: str) -> None:
    if RecallHoldKind(condition_kind) not in HOLDER_HOLD_KINDS:
        raise HolderRecallHoldNotAllowed(entry_id, "kind_not_allowed")


async def require_entry_holder(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    entry_id: UUID,
    scope_key: str,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence:
    subject = cast(
        UUID,
        (
            await session.execute(
                text(
                    "SELECT subject_party_id FROM request_engine.queue_entries "
                    "WHERE organization_id = :organization_id AND id = :entry_id"
                ),
                {"organization_id": organization_id, "entry_id": entry_id},
            )
        ).scalar_one(),
    )
    evidence = await require_subject_authority(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        subject_party_id=subject,
        scope_key=scope_key,
        allow_operator_override=False,
        inbound_contact=inbound_contact,
    )
    if evidence.mode != "holder_contact":
        raise SubjectAuthorityRequired(subject, scope_key)
    return evidence
