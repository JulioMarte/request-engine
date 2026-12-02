"""Active waitlist entries and open slot offers of the attested holder (E9)."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping

from request_engine.modules.queue.application.queries.holder_waitlist import (
    MAX_HOLDER_WAITLIST_ENTRIES,
    HolderSlotOffer,
    HolderWaitlistEntry,
)
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact

# The holder is the Party that currently possesses the sender's own number; queries
# never attest, and client-to-client Representations do not reach the waitlist.
_HOLDER = """
    SELECT cp.party_id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties p
      ON p.organization_id = cp.organization_id AND p.id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
      AND p.active
"""


class PostgresHolderWaitlistReader:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def list_holder_waitlist(
        self, organization_id: UUID, sender: InboundContact
    ) -> tuple[HolderWaitlistEntry, ...]:
        params = {
            "organization_id": organization_id,
            "channel": sender.channel,
            "value": sender.normalized_value,
            "limit": MAX_HOLDER_WAITLIST_ENTRIES,
        }
        async with tenant_transaction(self._session_factory, organization_id) as session:
            entries = (
                (
                    await session.execute(
                        text(
                            f"""
                            SELECT w.id, w.revision, w.status, w.offering_id, o.offering_key,
                                   o.display_name AS offering_display_name, w.subject_party_id,
                                   s.display_name AS subject_display_name, w.location_id,
                                   w.earliest_start, w.latest_start
                            FROM request_engine.waitlist_entries w
                            JOIN request_engine.offerings o
                              ON o.organization_id = w.organization_id AND o.id = w.offering_id
                            JOIN request_engine.parties s
                              ON s.organization_id = w.organization_id
                             AND s.id = w.subject_party_id
                            WHERE w.organization_id = :organization_id
                              AND w.status = 'active'
                              AND w.subject_party_id IN ({_HOLDER})
                            ORDER BY w.created_at, w.id
                            LIMIT :limit
                            """
                        ),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            entry_ids = [cast(UUID, row["id"]) for row in entries]
            offers: Sequence[RowMapping] = ()
            if entry_ids:
                offers = (
                    (
                        await session.execute(
                            text(
                                """
                                SELECT so.id, so.revision, so.expires_at, so.waitlist_entry_id,
                                       lower(op.during) AS start_at, upper(op.during) AS end_at,
                                       op.location_id
                                FROM request_engine.slot_offers so
                                JOIN request_engine.slot_opportunities op
                                  ON op.organization_id = so.organization_id
                                 AND op.id = so.slot_opportunity_id
                                WHERE so.organization_id = :organization_id
                                  AND so.waitlist_entry_id = ANY(:entry_ids)
                                  AND so.status = 'offered'
                                  AND so.expires_at > clock_timestamp()
                                ORDER BY so.expires_at, so.id
                                """
                            ),
                            {"organization_id": organization_id, "entry_ids": entry_ids},
                        )
                    )
                    .mappings()
                    .all()
                )
        by_entry: dict[UUID, list[HolderSlotOffer]] = defaultdict(list)
        for row in offers:
            by_entry[cast(UUID, row["waitlist_entry_id"])].append(
                HolderSlotOffer(
                    slot_offer_id=cast(UUID, row["id"]),
                    revision=int(row["revision"]),
                    expires_at=cast(datetime, row["expires_at"]),
                    start_at=cast(datetime, row["start_at"]),
                    end_at=cast(datetime, row["end_at"]),
                    location_id=cast(UUID | None, row["location_id"]),
                )
            )
        return tuple(
            HolderWaitlistEntry(
                waitlist_entry_id=cast(UUID, row["id"]),
                revision=int(row["revision"]),
                status=cast(str, row["status"]),
                offering_id=cast(UUID, row["offering_id"]),
                offering_key=cast(str, row["offering_key"]),
                offering_display_name=cast(str, row["offering_display_name"]),
                subject_party_id=cast(UUID, row["subject_party_id"]),
                subject_display_name=cast(str, row["subject_display_name"]),
                location_id=cast(UUID | None, row["location_id"]),
                earliest_start=cast(datetime | None, row["earliest_start"]),
                latest_start=cast(datetime | None, row["latest_start"]),
                offers=tuple(by_entry.get(cast(UUID, row["id"]), ())),
            )
            for row in entries
        )
