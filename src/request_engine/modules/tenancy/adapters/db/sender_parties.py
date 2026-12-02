"""Parties of the attested sender (``parties_list_mine``, review 2026-11-10 finding 4).

A read (never attests). The assistant used to look the sender's number up with
``parties_lookup`` and show «a nombre de <registered name>», even when the number's
possession had lapsed (recycled), staff had withdrawn it, or the record belonged to
somebody else. This query applies the holder rule instead: a value nobody may be presumed
to hold returns nothing; the current possessor is ``holder`` (name shown); otherwise the
single record an attested command would make the possessor is ``attestable`` with its
name withheld; other records listing the number are returned only when the sender named
them (``name``) and the name fits.
"""

from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.modules.tenancy.contracts.party_links import SenderParty
from request_engine.modules.tenancy.domain.party_names import name_fits
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact

_UNTRUSTED_SQL = text(
    "SELECT request_engine.contact_value_untrusted(:organization_id, :channel, :value)"
)
_ROWS_SQL = text(
    """
    SELECT p.id AS party_id, p.display_name,
           cp.possession_verified_at IS NOT NULL
             AND request_engine.contact_possession_is_current(
                     cp.possession_method, cp.possession_last_attested_at) AS holds,
           cp.belongs_to_party_id IS NULL AND NOT cp.listed_for_another
             AND cp.possession_blocked_at IS NULL AS eligible
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.active
      AND p.active
    ORDER BY p.created_at, p.id
    LIMIT 50
    """
)


class PostgresSenderParties:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_sender_parties(
        self, organization_id: UUID, sender: InboundContact, name: str | None
    ) -> tuple[SenderParty, ...]:
        params = {
            "organization_id": organization_id,
            "channel": sender.channel,
            "value": sender.normalized_value,
        }
        async with tenant_transaction(self._session_factory, organization_id) as session:
            if (await session.execute(_UNTRUSTED_SQL, params)).scalar_one():
                return ()
            rows = (await session.execute(_ROWS_SQL, params)).mappings().all()
        holder = next((row for row in rows if row["holds"]), None)
        eligible = [row for row in rows if row["eligible"]]
        attestable = eligible[0] if holder is None and len(eligible) == 1 else None
        result: list[SenderParty] = []
        seen: set[UUID] = set()
        for row in rows:
            party_id = cast(UUID, row["party_id"])
            if party_id in seen:
                continue
            seen.add(party_id)
            recorded = cast(str, row["display_name"])
            fits = name_fits(name, recorded) if name else None
            if row is holder:
                result.append(SenderParty(party_id, "holder", recorded, fits))
            elif row is attestable:
                result.append(SenderParty(party_id, "attestable", None, fits))
            elif fits:
                result.append(SenderParty(party_id, "listed", recorded, True))
        return tuple(result)
