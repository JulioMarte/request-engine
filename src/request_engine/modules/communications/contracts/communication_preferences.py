"""Recipient preferences other modules read or record in their own transaction (N2).

Receivables records a staff opt-out of payment reminders here (category ``billing``,
channel ``*``) and reads the person's explicit choice before falling back to its legacy
opt-out rows. Communications applies the same preferences itself when a step fires and
when a task is dispatched.
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

__all__ = ["CommunicationPreferences"]


class CommunicationPreferences(Protocol):
    async def record_choice(
        self,
        transaction: object,
        *,
        organization_id: UUID,
        party_id: UUID,
        category: str,
        channel: str,
        opted_in: bool,
        consent_source: str,
        evidence: str | None,
        principal_id: UUID,
    ) -> int:
        """Upsert the choice; returns its revision (unchanged choice = same revision)."""
        ...

    async def explicit_choice(
        self, transaction: object, *, organization_id: UUID, party_id: UUID, category: str
    ) -> bool | None:
        """The whole-category choice (``channel = *``): True opted in, False opted out,
        None never recorded."""
        ...
