"""PostgreSQL owner of the third-party consent envelope.

Create (one transaction): READ the Reservation through Booking's published port,
then idempotency, LOCK the holder's possession-verified WhatsApp contact point FOR
SHARE, expire stale live rows of the Reservation, WRITE the envelope and the
Communications intent, EMIT audit + outbox.

Respond: transaction A locks the envelope FOR UPDATE and the holder authority
(``lock_inbound_contact_party_authority``) FOR SHARE and records the answer.
After commit, Booking executes the change in its own transaction with the holder's
attested contact (never the operator override) under a key derived from the
envelope, and transaction B records the outcome. A row left ``accepted`` (crash or
transient failure between A and B) is resumed by replaying the respond command;
Booking's idempotency replays instead of changing the appointment twice.
"""

import json
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.contracts.consented_changes import (
    ConsentedChange,
    ConsentedChangeBookingPort,
    ConsentedChangeRejected,
    desired_local_parameters,
)
from request_engine.modules.requests.application.commands.third_party_consent import (
    RequestConsentByHolderContactCommand,
    RequestThirdPartyConsentCommand,
    RespondThirdPartyConsentCommand,
)
from request_engine.modules.requests.application.errors import (
    ConsentHolderProofRequired,
    ConsentHolderUnreachable,
    ConsentNotRequired,
    ConsentRequestAlreadyLive,
    ConsentRequestInvalid,
    ConsentRequestNotFound,
    ConsentRequestNotPending,
    ConsentRevisionConflict,
    ConsentTargetNotChangeable,
)
from request_engine.modules.requests.contracts.third_party_consent import (
    PendingThirdPartyConsent,
    ThirdPartyConsentAction,
    ThirdPartyConsentNotificationPort,
    ThirdPartyConsentRequest,
    ThirdPartyConsentStatus,
)
from request_engine.platform.audit.postgres import append_audit
from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.idempotency.postgres import (
    acquire_idempotency,
    command_fingerprint,
    complete_idempotency,
)
from request_engine.platform.outbox.postgres import append_outbox
from request_engine.platform.security.inbound_contact import InboundContact

_AGGREGATE = "ThirdPartyConsentRequest"
_CREATE_CAPABILITY = "requests.request_third_party_consent"
_RESPOND_CAPABILITY = "requests.respond_third_party_consent"
_LIVE_INDEX = "third_party_consent_requests_live_reservation_uq"
_SELECT = """
    SELECT id, reservation_id, holder_party_id, requester_party_id, requester_display_name,
           action, status, expires_at, revision, created_at, responded_at, completed_at,
           outcome_code, outcome_reservation_revision, expected_reservation_revision,
           action_parameters, holder_contact_point_id, responded_by_principal_id
    FROM request_engine.third_party_consent_requests
    WHERE organization_id = :organization_id AND id = :id
"""


class PostgresThirdPartyConsentCommands:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        booking: ConsentedChangeBookingPort,
        notification: ThirdPartyConsentNotificationPort,
    ) -> None:
        self._session_factory = session_factory
        self._booking = booking
        self._notification = notification

    async def read(
        self, organization_id: UUID, consent_request_id: UUID
    ) -> ThirdPartyConsentRequest | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = await _row(session, organization_id, consent_request_id, lock=False)
        return _from_row(row) if row is not None else None

    async def request_consent(
        self, command: RequestThirdPartyConsentCommand
    ) -> ThirdPartyConsentRequest:
        parameters: dict[str, object] = {}
        proposed_start_at: datetime | None = None
        if command.desired_local_date is not None and command.desired_local_time is not None:
            parameters = desired_local_parameters(
                command.desired_local_date, command.desired_local_time
            )
        elif command.action is ThirdPartyConsentAction.RESCHEDULE:
            try:
                parameters, proposed_start_at = self._booking.prepare_reschedule_parameters(
                    command.organization_id, cast(str, command.option_id)
                )
            except ConsentedChangeRejected as exc:
                raise ConsentRequestInvalid(f"option_id is not usable: {exc.code}") from None
        target = await self._booking.read_consent_target(
            command.organization_id, command.reservation_id
        )
        if target is None:
            raise ConsentRequestNotFound("Reservation", command.reservation_id)
        if target.status != "confirmed":
            raise ConsentTargetNotChangeable(f"Reservation is {target.status}")
        if target.revision != command.expected_reservation_revision:
            raise ConsentTargetNotChangeable("reservation_changed", target.revision)

        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_CREATE_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=_create_fingerprint(command),
            )
            if replay is not None:
                return _from_json(cast(dict[str, object], replay["consent_request"]))

            requester_party_id: UUID | None = None
            if command.requester_contact is not None:
                if await _contact_authority(
                    session,
                    command.organization_id,
                    command.requester_contact,
                    target.subject_party_id,
                ):
                    raise ConsentNotRequired()
                requester_party_id = await _possession_holder(
                    session, command.organization_id, command.requester_contact
                )
            holder_contact_point_id = await _lock_holder_contact_point(
                session, command.organization_id, target.subject_party_id
            )
            await _expire_stale(session, command.organization_id, command.reservation_id)
            # Owner 2026-11-10: a request nobody answers expires at min(24 h by default,
            # the appointment start) and then goes to staff; one that would already be
            # due (the appointment starts within a minute) is not created at all.
            if not await _starts_later(session, target.start_at):
                raise ConsentTargetNotChangeable("appointment_starting")
            consent_id = await _insert(
                session,
                command,
                holder_party_id=target.subject_party_id,
                holder_contact_point_id=holder_contact_point_id,
                requester_party_id=requester_party_id,
                parameters=parameters,
                appointment_start_at=target.start_at,
            )
            row = cast(RowMapping, await _row(session, command.organization_id, consent_id))
            consent = _from_row(row)
            task_id = await self._notification.create_third_party_consent_notification(
                session,
                organization_id=command.organization_id,
                consent_request_id=consent_id,
                holder_party_id=target.subject_party_id,
                holder_contact_point_id=holder_contact_point_id,
                render_context={
                    "consent_request_id": str(consent_id),
                    "action": command.action.value,
                    "requester_display_name": command.requester_display_name,
                    "appointment_start_at": target.start_at.isoformat(),
                    "proposed_start_at": (
                        proposed_start_at.isoformat() if proposed_start_at else None
                    ),
                    "desired_local_date": parameters.get("desired_local_date"),
                    "desired_local_time": parameters.get("desired_local_time"),
                    "expires_at": consent.expires_at.isoformat(),
                },
                expires_at=consent.expires_at,
            )
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_CREATE_CAPABILITY,
                aggregate_kind=_AGGREGATE,
                aggregate_id=consent_id,
                idempotency_id=idempotency_id,
                details={
                    "reservation_id": str(command.reservation_id),
                    "action": command.action.value,
                    "on_behalf_of_party_id": str(target.subject_party_id),
                    "requested_by_party_id": _optional_str(requester_party_id),
                    "requested_by_contact": (
                        command.requester_contact.audit_details()
                        if command.requester_contact is not None
                        else None
                    ),
                    "requested_by_display_name": command.requester_display_name,
                    "holder_contact_point_id": str(holder_contact_point_id),
                    "communication_task_id": str(task_id),
                    "reason": command.reason,
                },
            )
            await append_outbox(
                session,
                organization_id=command.organization_id,
                event_type="third_party_consent.requested.v1",
                aggregate_kind=_AGGREGATE,
                aggregate_id=consent_id,
                payload={
                    "consent_request_id": str(consent_id),
                    "reservation_id": str(command.reservation_id),
                    "action": command.action.value,
                },
            )
            await complete_idempotency(
                session, idempotency_id, {"consent_request": _to_json(consent)}
            )
            return consent

    async def request_by_holder_contact(
        self, command: RequestConsentByHolderContactCommand
    ) -> None:
        """E3: ask the holder found by number and day; the caller learns nothing.

        Every outcome (no current holder, no or several matching appointments, the
        requester already holding authority, an unreachable holder or a live request)
        returns normally, so the response cannot reveal another person's calendar.
        """

        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            holder_party_id = await _possession_holder(
                session, command.organization_id, command.holder_contact
            )
        if holder_party_id is None:
            return
        targets = await self._booking.find_holder_targets(
            command.organization_id, holder_party_id, command.local_date, command.offering_key
        )
        if len(targets) != 1:
            return
        target = targets[0]
        try:
            await self.request_consent(
                RequestThirdPartyConsentCommand(
                    organization_id=command.organization_id,
                    principal_id=command.principal_id,
                    reservation_id=target.reservation_id,
                    expected_reservation_revision=target.revision,
                    action=command.action,
                    idempotency_key=f"by-holder-contact:{command.idempotency_key}",
                    expires_in_minutes=command.expires_in_minutes,
                    reason=command.reason,
                    requester_display_name=command.requester_display_name.strip(),
                    requester_contact=command.requester_contact,
                    desired_local_date=command.desired_local_date,
                    desired_local_time=command.desired_local_time,
                )
            )
        except (
            ConsentNotRequired,
            ConsentHolderUnreachable,
            ConsentRequestAlreadyLive,
            ConsentTargetNotChangeable,
            ConsentRequestNotFound,
        ):
            return

    async def list_pending_for_holder(
        self, organization_id: UUID, holder_contact: InboundContact
    ) -> tuple[PendingThirdPartyConsent, ...]:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            holder_party_id = await _possession_holder(session, organization_id, holder_contact)
            if holder_party_id is None:
                return ()
            rows = (
                (
                    await session.execute(
                        text(
                            """
                            SELECT id, revision, action, requester_display_name,
                                   reservation_id, action_parameters, expires_at
                            FROM request_engine.third_party_consent_requests
                            WHERE organization_id = :organization_id
                              AND holder_party_id = :holder_party_id
                              AND status = 'pending'
                              AND expires_at > clock_timestamp()
                            ORDER BY created_at, id
                            LIMIT 20
                            """
                        ),
                        {"organization_id": organization_id, "holder_party_id": holder_party_id},
                    )
                )
                .mappings()
                .all()
            )
        pending: list[PendingThirdPartyConsent] = []
        for row in rows:
            target = await self._booking.read_consent_target(
                organization_id, cast(UUID, row["reservation_id"])
            )
            if target is None:
                continue
            parameters = cast(dict[str, object], row["action_parameters"])
            proposed = parameters.get("start_at")
            pending.append(
                PendingThirdPartyConsent(
                    id=cast(UUID, row["id"]),
                    revision=int(row["revision"]),
                    action=ThirdPartyConsentAction(row["action"]),
                    requester_display_name=cast(str | None, row["requester_display_name"]),
                    reservation_id=target.reservation_id,
                    appointment_start_at=target.start_at,
                    offering_display_name=target.offering_display_name,
                    proposed_start_at=(
                        datetime.fromisoformat(cast(str, proposed)) if proposed else None
                    ),
                    desired_local_date=cast(str | None, parameters.get("desired_local_date")),
                    desired_local_time=cast(str | None, parameters.get("desired_local_time")),
                    expires_at=cast(datetime, row["expires_at"]),
                )
            )
        return tuple(pending)

    async def respond(self, command: RespondThirdPartyConsentCommand) -> ThirdPartyConsentRequest:
        consent, idempotency_id = await self._record_answer(command)
        if consent.status is not ThirdPartyConsentStatus.ACCEPTED:
            return consent
        return await self._execute(
            command.organization_id, consent.id, command.holder_contact, idempotency_id
        )

    async def _record_answer(
        self, command: RespondThirdPartyConsentCommand
    ) -> tuple[ThirdPartyConsentRequest, UUID]:
        async with tenant_transaction(self._session_factory, command.organization_id) as session:
            idempotency_id, replay = await acquire_idempotency(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                capability=_RESPOND_CAPABILITY,
                idempotency_key=command.idempotency_key,
                fingerprint=command_fingerprint(
                    _RESPOND_CAPABILITY,
                    {
                        "consent_request_id": command.consent_request_id,
                        "expected_revision": command.expected_revision,
                        "accepted": command.accepted,
                        "holder_contact": command.holder_contact.audit_details(),
                    },
                ),
            )
            row = await _row(session, command.organization_id, command.consent_request_id)
            if row is None:
                raise ConsentRequestNotFound("ThirdPartyConsentRequest", command.consent_request_id)
            if replay is not None:
                # The receipt proves this answer was admitted; resume from current state.
                return _from_row(row), idempotency_id
            if (
                row["status"] == ThirdPartyConsentStatus.ACCEPTED.value
                and command.accepted
                and row["outcome_code"] is None
            ):
                # The holder's yes is already recorded but its outcome is not: resume
                # execution (Booking re-checks the holder's authority itself).
                await _require_holder(session, command, row)
                current = _from_row(row)
                await complete_idempotency(
                    session, idempotency_id, {"consent_request": _to_json(current)}
                )
                return current, idempotency_id
            if int(row["revision"]) != command.expected_revision:
                raise ConsentRevisionConflict(
                    command.consent_request_id, command.expected_revision, int(row["revision"])
                )
            if row["status"] != ThirdPartyConsentStatus.PENDING.value:
                raise ConsentRequestNotPending(command.consent_request_id, str(row["status"]))
            expired = await expire_if_due(session, command.organization_id, row)
            if expired:
                status, outcome = ThirdPartyConsentStatus.EXPIRED, "expired"
                authority: dict[str, object] = {}
            else:
                authority = await _require_holder(session, command, row)
                status = (
                    ThirdPartyConsentStatus.ACCEPTED
                    if command.accepted
                    else ThirdPartyConsentStatus.DECLINED
                )
                outcome = None if command.accepted else "holder_declined"
                await session.execute(
                    text(
                        """
                        UPDATE request_engine.third_party_consent_requests
                        SET status = :status,
                            responded_at = clock_timestamp(),
                            responded_by_principal_id = :principal_id,
                            outcome_code = :outcome,
                            completed_at = CASE WHEN :terminal THEN clock_timestamp() END,
                            revision = revision + 1
                        WHERE organization_id = :organization_id AND id = :id
                        """
                    ),
                    {
                        "status": status.value,
                        "principal_id": command.principal_id,
                        "outcome": outcome,
                        "terminal": not command.accepted,
                        "organization_id": command.organization_id,
                        "id": command.consent_request_id,
                    },
                )
            current = _from_row(
                cast(
                    RowMapping,
                    await _row(session, command.organization_id, command.consent_request_id),
                )
            )
            await append_audit(
                session,
                organization_id=command.organization_id,
                principal_id=command.principal_id,
                command_name=_RESPOND_CAPABILITY,
                aggregate_kind=_AGGREGATE,
                aggregate_id=current.id,
                idempotency_id=idempotency_id,
                details={
                    "reservation_id": str(current.reservation_id),
                    "status": status.value,
                    "on_behalf_of_party_id": str(current.holder_party_id),
                    "requested_by_party_id": _optional_str(current.requester_party_id),
                    "holder_authority": authority,
                },
            )
            await append_outbox(
                session,
                organization_id=command.organization_id,
                event_type="third_party_consent.answered.v1",
                aggregate_kind=_AGGREGATE,
                aggregate_id=current.id,
                payload={"consent_request_id": str(current.id), "status": status.value},
            )
            await complete_idempotency(
                session, idempotency_id, {"consent_request": _to_json(current)}
            )
            return current, idempotency_id

    async def _execute(
        self,
        organization_id: UUID,
        consent_request_id: UUID,
        holder_contact: InboundContact,
        idempotency_id: UUID,
    ) -> ThirdPartyConsentRequest:
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = cast(RowMapping, await _row(session, organization_id, consent_request_id, False))
        outcome_code = "executed"
        reservation_revision: int | None = None
        try:
            reservation = await self._booking.execute_consented_change(
                ConsentedChange(
                    organization_id=organization_id,
                    # The Principal that relayed the holder's answer; the authority
                    # Booking checks is the holder's attested contact point.
                    principal_id=cast(UUID, row["responded_by_principal_id"]),
                    reservation_id=cast(UUID, row["reservation_id"]),
                    expected_revision=int(row["expected_reservation_revision"]),
                    holder_contact=holder_contact,
                    idempotency_key=f"third-party-consent:{consent_request_id}:execute:v1",
                    action=cast(str, row["action"]),
                    parameters=cast(dict[str, object], row["action_parameters"]),
                    reason="Cambio pedido por un tercero y confirmado por el titular",
                )
            )
            reservation_revision = reservation.revision
        except ConsentedChangeRejected as exc:
            outcome_code = exc.code
        return await self._record_outcome(
            organization_id, consent_request_id, outcome_code, reservation_revision, idempotency_id
        )

    async def _record_outcome(
        self,
        organization_id: UUID,
        consent_request_id: UUID,
        outcome_code: str,
        reservation_revision: int | None,
        idempotency_id: UUID,
    ) -> ThirdPartyConsentRequest:
        executed = reservation_revision is not None
        async with tenant_transaction(self._session_factory, organization_id) as session:
            row = cast(RowMapping, await _row(session, organization_id, consent_request_id))
            if row["status"] != ThirdPartyConsentStatus.ACCEPTED.value:
                return _from_row(row)
            status = (
                ThirdPartyConsentStatus.EXECUTED
                if executed
                else ThirdPartyConsentStatus.EXECUTION_FAILED
            )
            await session.execute(
                text(
                    """
                    UPDATE request_engine.third_party_consent_requests
                    SET status = :status,
                        outcome_code = :outcome_code,
                        outcome_reservation_revision = :reservation_revision,
                        completed_at = clock_timestamp(),
                        revision = revision + 1
                    WHERE organization_id = :organization_id AND id = :id
                    """
                ),
                {
                    "status": status.value,
                    "outcome_code": outcome_code,
                    "reservation_revision": reservation_revision,
                    "organization_id": organization_id,
                    "id": consent_request_id,
                },
            )
            current = _from_row(
                cast(RowMapping, await _row(session, organization_id, consent_request_id))
            )
            await append_audit(
                session,
                organization_id=organization_id,
                principal_id=cast(UUID, row["responded_by_principal_id"]),
                command_name="requests.execute_third_party_consent",
                aggregate_kind=_AGGREGATE,
                aggregate_id=consent_request_id,
                idempotency_id=idempotency_id,
                details={
                    "reservation_id": str(current.reservation_id),
                    "status": status.value,
                    "outcome_code": outcome_code,
                    "reservation_revision": reservation_revision,
                    "on_behalf_of_party_id": str(current.holder_party_id),
                    "requested_by_party_id": _optional_str(current.requester_party_id),
                },
            )
            await append_outbox(
                session,
                organization_id=organization_id,
                event_type="third_party_consent.completed.v1",
                aggregate_kind=_AGGREGATE,
                aggregate_id=consent_request_id,
                payload={
                    "consent_request_id": str(consent_request_id),
                    "status": status.value,
                    "outcome_code": outcome_code,
                },
            )
            return current


async def _row(
    session: AsyncSession, organization_id: UUID, consent_request_id: UUID, lock: bool = True
) -> RowMapping | None:
    sql = _SELECT + (" FOR UPDATE" if lock else "")
    result = await session.execute(
        text(sql), {"organization_id": organization_id, "id": consent_request_id}
    )
    return result.mappings().first()


async def _contact_authority(
    session: AsyncSession, organization_id: UUID, contact: InboundContact, subject_party_id: UUID
) -> bool:
    result = await session.execute(
        text(
            """
            SELECT contact_point_id
            FROM request_engine.lock_inbound_contact_party_authority(
                :organization_id, :channel, :value, :subject_party_id, 'appointments.manage'
            )
            """
        ),
        {
            "organization_id": organization_id,
            "channel": contact.channel,
            "value": contact.normalized_value,
            "subject_party_id": subject_party_id,
        },
    )
    return result.first() is not None


async def _possession_holder(
    session: AsyncSession, organization_id: UUID, contact: InboundContact
) -> UUID | None:
    result = await session.execute(
        text(
            """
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
        ),
        {
            "organization_id": organization_id,
            "channel": contact.channel,
            "value": contact.normalized_value,
        },
    )
    party_id = result.scalar_one_or_none()
    return cast(UUID | None, party_id)


async def _lock_holder_contact_point(
    session: AsyncSession, organization_id: UUID, holder_party_id: UUID
) -> UUID:
    result = await session.execute(
        text(
            """
            SELECT cp.id
            FROM request_engine.party_contact_points cp
            JOIN request_engine.parties p
              ON p.organization_id = cp.organization_id AND p.id = cp.party_id
            WHERE cp.organization_id = :organization_id
              AND cp.party_id = :party_id
              AND cp.channel = 'whatsapp'
              AND cp.possession_verified_at IS NOT NULL
              AND request_engine.contact_possession_is_current(
                      cp.possession_method, cp.possession_last_attested_at)
              AND cp.active
              AND p.active
            ORDER BY (cp.role = 'primary') DESC, cp.created_at, cp.id
            LIMIT 1
            FOR SHARE OF cp
            """
        ),
        {"organization_id": organization_id, "party_id": holder_party_id},
    )
    contact_point_id = result.scalar_one_or_none()
    if contact_point_id is None:
        raise ConsentHolderUnreachable(holder_party_id)
    return cast(UUID, contact_point_id)


async def _starts_later(session: AsyncSession, start_at: datetime) -> bool:
    result = await session.execute(
        text("SELECT CAST(:start_at AS timestamptz) > clock_timestamp() + interval '1 minute'"),
        {"start_at": start_at},
    )
    return bool(result.scalar_one())


async def _expire_stale(session: AsyncSession, organization_id: UUID, reservation_id: UUID) -> None:
    await session.execute(
        text(
            """
            UPDATE request_engine.third_party_consent_requests
            SET status = 'expired',
                outcome_code = 'expired',
                completed_at = clock_timestamp(),
                revision = revision + 1
            WHERE organization_id = :organization_id
              AND reservation_id = :reservation_id
              AND status = 'pending'
              AND expires_at <= clock_timestamp()
            """
        ),
        {"organization_id": organization_id, "reservation_id": reservation_id},
    )


async def expire_if_due(session: AsyncSession, organization_id: UUID, row: RowMapping) -> bool:
    result = await session.execute(
        text(
            """
            UPDATE request_engine.third_party_consent_requests
            SET status = 'expired',
                outcome_code = 'expired',
                completed_at = clock_timestamp(),
                revision = revision + 1
            WHERE organization_id = :organization_id
              AND id = :id
              AND status = 'pending'
              AND expires_at <= clock_timestamp()
            RETURNING id
            """
        ),
        {"organization_id": organization_id, "id": row["id"]},
    )
    return result.first() is not None


async def _require_holder(
    session: AsyncSession, command: RespondThirdPartyConsentCommand, row: RowMapping
) -> dict[str, object]:
    authority = (
        (
            await session.execute(
                text(
                    """
                    SELECT contact_point_id, acting_party_id, party_representation_id
                    FROM request_engine.lock_inbound_contact_party_authority(
                        :organization_id, :channel, :value, :holder_party_id,
                        'appointments.manage'
                    )
                    """
                ),
                {
                    "organization_id": command.organization_id,
                    "channel": command.holder_contact.channel,
                    "value": command.holder_contact.normalized_value,
                    "holder_party_id": row["holder_party_id"],
                },
            )
        )
        .mappings()
        .first()
    )
    # A representative may act directly, but consent is the holder's own word.
    if authority is None or authority["party_representation_id"] is not None:
        raise ConsentHolderProofRequired()
    return {
        "mode": "holder_contact",
        "contact_point_id": str(authority["contact_point_id"]),
        "acting_party_id": str(authority["acting_party_id"]),
    }


async def _insert(
    session: AsyncSession,
    command: RequestThirdPartyConsentCommand,
    *,
    holder_party_id: UUID,
    holder_contact_point_id: UUID,
    requester_party_id: UUID | None,
    parameters: dict[str, object],
    appointment_start_at: datetime,
) -> UUID:
    contact = command.requester_contact
    try:
        async with session.begin_nested():
            result = await session.execute(
                text(
                    """
                    INSERT INTO request_engine.third_party_consent_requests (
                        organization_id, reservation_id, expected_reservation_revision,
                        holder_party_id, holder_contact_point_id, requester_party_id,
                        requester_contact_channel, requester_contact_value,
                        requester_display_name, action, action_parameters, expires_at,
                        created_by_principal_id
                    ) VALUES (
                        :organization_id, :reservation_id, :expected_revision,
                        :holder_party_id, :holder_contact_point_id, :requester_party_id,
                        :contact_channel, :contact_value, :display_name, :action,
                        CAST(:parameters AS jsonb),
                        LEAST(
                            clock_timestamp() + make_interval(mins => :expires_in_minutes),
                            CAST(:appointment_start_at AS timestamptz)
                        ),
                        :principal_id
                    )
                    RETURNING id
                    """
                ),
                {
                    "organization_id": command.organization_id,
                    "reservation_id": command.reservation_id,
                    "expected_revision": command.expected_reservation_revision,
                    "holder_party_id": holder_party_id,
                    "holder_contact_point_id": holder_contact_point_id,
                    "requester_party_id": requester_party_id,
                    "contact_channel": contact.channel if contact else None,
                    "contact_value": contact.normalized_value if contact else None,
                    "display_name": command.requester_display_name,
                    "action": command.action.value,
                    "parameters": json.dumps(parameters, sort_keys=True, separators=(",", ":")),
                    "expires_in_minutes": command.expires_in_minutes,
                    "appointment_start_at": appointment_start_at,
                    "principal_id": command.principal_id,
                },
            )
    except IntegrityError as exc:
        if _LIVE_INDEX in str(exc.orig):
            raise ConsentRequestAlreadyLive(command.reservation_id) from None
        raise
    return cast(UUID, result.scalar_one())


def _create_fingerprint(command: RequestThirdPartyConsentCommand) -> str:
    return command_fingerprint(
        _CREATE_CAPABILITY,
        {
            "reservation_id": command.reservation_id,
            "expected_reservation_revision": command.expected_reservation_revision,
            "action": command.action.value,
            "option_id": command.option_id,
            "reason": command.reason,
            "requester_display_name": command.requester_display_name,
            "requester_contact": (
                command.requester_contact.audit_details()
                if command.requester_contact is not None
                else None
            ),
            "expires_in_minutes": command.expires_in_minutes,
            **(
                {
                    "desired_local_date": command.desired_local_date.isoformat(),
                    "desired_local_time": command.desired_local_time.strftime("%H:%M"),
                }
                if command.desired_local_date is not None and command.desired_local_time is not None
                else {}
            ),
        },
    )


def _from_row(row: RowMapping) -> ThirdPartyConsentRequest:
    revision = row["outcome_reservation_revision"]
    return ThirdPartyConsentRequest(
        id=cast(UUID, row["id"]),
        reservation_id=cast(UUID, row["reservation_id"]),
        holder_party_id=cast(UUID, row["holder_party_id"]),
        requester_party_id=cast(UUID | None, row["requester_party_id"]),
        requester_display_name=cast(str | None, row["requester_display_name"]),
        action=ThirdPartyConsentAction(row["action"]),
        status=ThirdPartyConsentStatus(row["status"]),
        expires_at=cast(datetime, row["expires_at"]),
        revision=int(row["revision"]),
        created_at=cast(datetime, row["created_at"]),
        responded_at=cast(datetime | None, row["responded_at"]),
        completed_at=cast(datetime | None, row["completed_at"]),
        outcome_code=cast(str | None, row["outcome_code"]),
        outcome_reservation_revision=int(revision) if revision is not None else None,
    )


def _to_json(consent: ThirdPartyConsentRequest) -> dict[str, object]:
    return {
        "id": str(consent.id),
        "reservation_id": str(consent.reservation_id),
        "holder_party_id": str(consent.holder_party_id),
        "requester_party_id": _optional_str(consent.requester_party_id),
        "requester_display_name": consent.requester_display_name,
        "action": consent.action.value,
        "status": consent.status.value,
        "expires_at": consent.expires_at.isoformat(),
        "revision": consent.revision,
        "created_at": consent.created_at.isoformat(),
        "responded_at": _optional_iso(consent.responded_at),
        "completed_at": _optional_iso(consent.completed_at),
        "outcome_code": consent.outcome_code,
        "outcome_reservation_revision": consent.outcome_reservation_revision,
    }


def _from_json(value: dict[str, object]) -> ThirdPartyConsentRequest:
    requester = value["requester_party_id"]
    outcome_revision = value["outcome_reservation_revision"]
    return ThirdPartyConsentRequest(
        id=UUID(cast(str, value["id"])),
        reservation_id=UUID(cast(str, value["reservation_id"])),
        holder_party_id=UUID(cast(str, value["holder_party_id"])),
        requester_party_id=UUID(cast(str, requester)) if requester is not None else None,
        requester_display_name=cast(str | None, value["requester_display_name"]),
        action=ThirdPartyConsentAction(cast(str, value["action"])),
        status=ThirdPartyConsentStatus(cast(str, value["status"])),
        expires_at=datetime.fromisoformat(cast(str, value["expires_at"])),
        revision=cast(int, value["revision"]),
        created_at=datetime.fromisoformat(cast(str, value["created_at"])),
        responded_at=_optional_datetime(value["responded_at"]),
        completed_at=_optional_datetime(value["completed_at"]),
        outcome_code=cast(str | None, value["outcome_code"]),
        outcome_reservation_revision=(
            cast(int, outcome_revision) if outcome_revision is not None else None
        ),
    )


def _optional_str(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def _optional_iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _optional_datetime(value: object) -> datetime | None:
    return datetime.fromisoformat(cast(str, value)) if value is not None else None
