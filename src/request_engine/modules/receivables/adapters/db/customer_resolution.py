"""Resolve the external customer reference to an EXISTING Party of this business only.

Order: ``party_id`` (must be an active Party of the organization), then cédula (active
``cedula`` identity document), then phone (an active own phone or WhatsApp contact point),
then email. A key resolves only when exactly one active Party matches; an unknown or
ambiguous reference leaves the receivable ``unresolved`` (stored, never reminded). Nothing
here creates a Party, a contact point or a document.
"""

from __future__ import annotations

import re
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.receivables.application.commands import CustomerReference
from request_engine.modules.receivables.domain.reminders import (
    ReceivableValueInvalid,
    Resolution,
)
from request_engine.platform.public_contacts import (
    PublicContactValidationError,
    normalize_public_contact_value,
)

_CEDULA_SEPARATORS = re.compile(r"[\s\-]")
_CEDULA = re.compile(r"^\d{11}$")


def normalized_reference(customer: CustomerReference) -> dict[str, str]:
    reference: dict[str, str] = {}
    if customer.party_id is not None:
        reference["party_id"] = str(customer.party_id)
    if customer.cedula is not None:
        digits = _CEDULA_SEPARATORS.sub("", customer.cedula.strip())
        if _CEDULA.fullmatch(digits) is None:
            raise ReceivableValueInvalid("customer.cedula must be exactly 11 digits")
        reference["cedula"] = digits
    for channel, value in (("phone", customer.phone), ("email", customer.email)):
        if value is None:
            continue
        try:
            reference[channel] = normalize_public_contact_value(channel, value)
        except PublicContactValidationError as exc:
            raise ReceivableValueInvalid(f"customer.{channel}: {exc}") from None
    if not reference:
        raise ReceivableValueInvalid("customer needs party_id, cedula, phone or email")
    return reference


_PARTY = """
    SELECT DISTINCT p.id FROM request_engine.parties p
     WHERE p.organization_id = :org AND p.active AND p.id = CAST(:value AS uuid)
"""
_CEDULA_SQL = """
    SELECT DISTINCT d.party_id FROM request_engine.party_identity_documents d
      JOIN request_engine.parties p ON p.organization_id = d.organization_id AND p.id = d.party_id
     WHERE d.organization_id = :org AND d.active AND p.active
       AND d.kind = 'cedula' AND d.normalized_value = :value
"""
_CONTACT_SQL = """
    SELECT DISTINCT cp.party_id FROM request_engine.party_contact_points cp
      JOIN request_engine.parties p ON p.organization_id = cp.organization_id
                                   AND p.id = cp.party_id
     WHERE cp.organization_id = :org AND cp.active AND p.active
       AND cp.belongs_to_party_id IS NULL
       AND cp.channel = ANY(CAST(:channels AS text[])) AND cp.normalized_value = :value
"""


async def _unique(session: AsyncSession, sql: str, params: dict[str, object]) -> UUID | None:
    rows = (await session.execute(text(sql + " LIMIT 2"), params)).all()
    return cast(UUID, rows[0][0]) if len(rows) == 1 else None


async def resolve_customer(
    session: AsyncSession, organization_id: UUID, reference: dict[str, str]
) -> tuple[UUID | None, Resolution]:
    attempts: tuple[tuple[str, Resolution, str, dict[str, object]], ...] = (
        ("party_id", Resolution.PARTY_ID, _PARTY, {}),
        ("cedula", Resolution.CEDULA, _CEDULA_SQL, {}),
        ("phone", Resolution.PHONE, _CONTACT_SQL, {"channels": ["phone", "whatsapp"]}),
        ("email", Resolution.EMAIL, _CONTACT_SQL, {"channels": ["email"]}),
    )
    for key, resolution, sql, extra in attempts:
        value = reference.get(key)
        if value is None:
            continue
        party_id = await _unique(session, sql, {"org": organization_id, "value": value, **extra})
        if party_id is not None:
            return party_id, resolution
    return None, Resolution.UNRESOLVED
