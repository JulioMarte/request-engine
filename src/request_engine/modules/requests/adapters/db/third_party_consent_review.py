"""PostgreSQL staff follow-up of unanswered third-party consent requests.

List (query): requests that expired without the holder's answer, stored ``expired`` or
still ``pending`` past ``expires_at`` (there is no sweeper: the list applies expiry at read
time), not yet reviewed, created in the last 30 days. Appointment facts come from
Booking's published port, never from Booking tables.

Review (command, one transaction): idempotency, LOCK the request ``FOR UPDATE``,
VALIDATE the expected revision and that it is unanswered, WRITE the expiry first when it
is still a due ``pending`` row (the same transition a holder's late answer would record),
then the one-time staff review (the transition guard allows exactly that), EMIT audit +
outbox.
"""

from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.consented_changes import ConsentedChangeBookingPort
from request_engine.modules.requests.adapters.db.third_party_consent_commands import (
    expire_if_due,
)
from request_engine.modules.requests.application.commands.third_party_consent_review import (
    ListUnansweredConsentsQuery,
    ReviewUnansweredConsentCommand,
)
from request_engine.modules.requests.application.errors import (
    ConsentRequestNotExpired,
    ConsentRequestNotFound,
    ConsentRevisionConflict,
)
from request_engine.modules.requests.contracts.third_party_consent import (
    ThirdPartyConsentAction,
    UnansweredThirdPartyConsent,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox

_AGGREGATE = "ThirdPartyConsentRequest"
_REVIEW_CAPABILITY = "requests.review_third_party_consent"
_COLUMNS = """
    c.id, c.revision, c.action, c.status, c.requester_display_name,
    c.requester_contact_channel, c.requester_contact_value, c.holder_party_id,
    holder.display_name AS holder_display_name, c.reservation_id, c.action_parameters,
    c.expires_at, c.created_at, c.staff_reviewed_at, c.staff_review_note
"""
_FROM = """
    FROM request_engine.third_party_consent_requests c
    JOIN request_engine.parties holder
      ON holder.organization_id = c.organization_id AND holder.id = c.holder_party_id
"""


class PostgresThirdPartyConsentReview:
    def __init__(
        self, session_factory: SessionFactory, *, booking: ConsentedChangeBookingPort
    ) -> None:
        self._session_factory = session_factory
        self._booking = booking

    async def list_unanswered(
        self, query: ListUnansweredConsentsQuery
    ) -> tuple[UnansweredThirdPartyConsent, ...]:
        async with tenant_transaction(self._session_factory, query.organization_id) as session:
            rows = (
                (
                    await session.execute(
                        text(
                            f"SELECT {_COLUMNS} {_FROM}"
                            """
                            WHERE c.organization_id = :organization_id
                              AND c.staff_reviewed_at IS NULL
                              AND (c.status = 'expired'
                                   OR (c.status = 'pending'
                                       AND c.expires_at <= clock_timestamp()))
                              AND c.created_at > clock_timestamp() - interval '30 days'
                            ORDER BY c.expires_at, c.id
                            LIMIT :limit
                            """
                        ),
                        {"organization_id": query.organization_id, "limit": query.limit},
                    )
                )
                .mappings()
                .all()
            )
        items = [await self._item(query.organization_id, row) for row in rows]
        # Most urgent appointment first; an appointment Booking no longer shows goes last.
        return tuple(
            sorted(
                items,
                key=lambda item: (
                    item.appointment_start_at is None,
                    item.appointment_start_at or item.expires_at,
                    str(item.id),
                ),
            )
        )

    async def review(self, command: ReviewUnansweredConsentCommand) -> UnansweredThirdPartyConsent:
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_REVIEW_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=command_fingerprint(
                    _REVIEW_CAPABILITY,
                    {
                        "consent_request_id": command.consent_request_id,
                        "expected_revision": command.expected_revision,
                        "note": command.note,
                    },
                ),
            )
            if replay is None:
                await self._record_review(session, command, idempotency_id)
            row = await _locked_row(session, command.organization_id, command.consent_request_id)
            if row is None:
                raise ConsentRequestNotFound(_AGGREGATE, command.consent_request_id)
        return await self._item(command.organization_id, row)

    async def _record_review(
        self, session: AsyncSession, command: ReviewUnansweredConsentCommand, idempotency_id: UUID
    ) -> None:
        row = await _locked_row(session, command.organization_id, command.consent_request_id)
        if row is None:
            raise ConsentRequestNotFound(_AGGREGATE, command.consent_request_id)
        if int(row["revision"]) != command.expected_revision:
            raise ConsentRevisionConflict(
                command.consent_request_id, command.expected_revision, int(row["revision"])
            )
        if row["staff_reviewed_at"] is not None:
            raise ConsentRequestNotExpired(command.consent_request_id, "already_reviewed")
        status = cast(str, row["status"])
        if status == "pending":
            if not await expire_if_due(session, command.organization_id, row):
                raise ConsentRequestNotExpired(command.consent_request_id, "still_pending")
        elif status != "expired":
            raise ConsentRequestNotExpired(command.consent_request_id, status)
        await session.execute(
            text(
                """
                UPDATE request_engine.third_party_consent_requests
                SET staff_reviewed_at = clock_timestamp(),
                    staff_reviewed_by_principal_id = :principal_id,
                    staff_review_note = :note,
                    revision = revision + 1
                WHERE organization_id = :organization_id AND id = :id
                """
            ),
            {
                "organization_id": command.organization_id,
                "id": command.consent_request_id,
                "principal_id": command.principal_id,
                "note": command.note,
            },
        )
        await append_audit(
            session,
            organization_id=command.organization_id,
            principal_id=command.principal_id,
            command_name=_REVIEW_CAPABILITY,
            aggregate_kind=_AGGREGATE,
            aggregate_id=command.consent_request_id,
            idempotency_id=idempotency_id,
            details={
                "reservation_id": str(row["reservation_id"]),
                "action": row["action"],
                "expired_at_review": status == "pending",
            },
        )
        await append_outbox(
            session,
            organization_id=command.organization_id,
            event_type="third_party_consent.staff_reviewed.v1",
            aggregate_kind=_AGGREGATE,
            aggregate_id=command.consent_request_id,
            payload={
                "consent_request_id": str(command.consent_request_id),
                "reservation_id": str(row["reservation_id"]),
            },
        )
        await complete_idempotency(
            session, idempotency_id, {"consent_request_id": str(command.consent_request_id)}
        )

    async def _item(self, organization_id: UUID, row: RowMapping) -> UnansweredThirdPartyConsent:
        target = await self._booking.read_consent_target(
            organization_id, cast(UUID, row["reservation_id"])
        )
        parameters = cast(dict[str, object], row["action_parameters"])
        proposed = parameters.get("start_at")
        return UnansweredThirdPartyConsent(
            id=cast(UUID, row["id"]),
            revision=int(row["revision"]),
            action=ThirdPartyConsentAction(row["action"]),
            requester_display_name=cast(str | None, row["requester_display_name"]),
            requester_contact_channel=cast(str | None, row["requester_contact_channel"]),
            requester_contact_value=cast(str | None, row["requester_contact_value"]),
            holder_party_id=cast(UUID, row["holder_party_id"]),
            holder_display_name=cast(str, row["holder_display_name"]),
            reservation_id=cast(UUID, row["reservation_id"]),
            appointment_start_at=target.start_at if target is not None else None,
            appointment_status=target.status if target is not None else None,
            offering_display_name=(
                target.offering_display_name or None if target is not None else None
            ),
            proposed_start_at=datetime.fromisoformat(cast(str, proposed)) if proposed else None,
            desired_local_date=cast(str | None, parameters.get("desired_local_date")),
            desired_local_time=cast(str | None, parameters.get("desired_local_time")),
            expires_at=cast(datetime, row["expires_at"]),
            created_at=cast(datetime, row["created_at"]),
            staff_reviewed_at=cast(datetime | None, row["staff_reviewed_at"]),
            staff_review_note=cast(str | None, row["staff_review_note"]),
        )


async def _locked_row(
    session: AsyncSession, organization_id: UUID, consent_request_id: UUID
) -> RowMapping | None:
    return (
        (
            await session.execute(
                text(
                    f"SELECT {_COLUMNS} {_FROM}"
                    " WHERE c.organization_id = :organization_id AND c.id = :id"
                    " FOR UPDATE OF c"
                ),
                {"organization_id": organization_id, "id": consent_request_id},
            )
        )
        .mappings()
        .first()
    )
