from dataclasses import dataclass
from typing import cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.application.errors import (
    PatientReasonNotApplicable,
    SubjectAuthorityRequired,
)
from request_engine.modules.booking.contracts.arrival_estimates import ArrivalEstimateSource
from request_engine.modules.tenancy.contracts.authority import AuthorityKind
from request_engine.platform.security.inbound_contact import InboundContact
from request_engine.platform.security.operational_authority import (
    representation_principal_id,
)

_MANAGE = "appointments.manage"
_BOOK = "appointments.book"


@dataclass(frozen=True, slots=True)
class SubjectAuthorityEvidence:
    mode: str
    scope_key: str
    representation_id: UUID | None = None
    authority_kind: AuthorityKind | None = None
    contact_point_id: UUID | None = None
    acting_party_id: UUID | None = None
    party_representation_id: UUID | None = None
    booked_by_contact: InboundContact | None = None

    def derived_source_kind(self) -> ArrivalEstimateSource:
        if self.mode == "operator":
            return ArrivalEstimateSource.OPERATOR
        return ArrivalEstimateSource.CUSTOMER

    def initiated_by(self) -> str:
        """Who initiated a lifecycle mutation, for patient-notice decisions.

        Only the operator override (staff, owner, or an agent acting on staff
        instruction without an attested patient contact) is the business. A holder's
        own contact, a client-to-client Representation, the booked-by number and the
        Principal's own Party Representation are the patient side: they already know.
        """

        return "business" if self.mode == "operator" else "customer"

    def require_patient_reason_applicable(
        self, patient_reason: str | None, reservation_id: UUID
    ) -> None:
        """A patient-facing reason only accompanies a change the business made.

        The patient side is never notified of its own change, so a reason there would
        be silently dropped; reject it instead (422 patient_reason_not_applicable).
        """

        if patient_reason is not None and self.initiated_by() != "business":
            raise PatientReasonNotApplicable(reservation_id)

    def audit_details(self) -> dict[str, object]:
        details: dict[str, object] = {
            "mode": self.mode,
            "scope_key": self.scope_key,
            "representation_id": (
                str(self.representation_id) if self.representation_id is not None else None
            ),
            "authority_kind": (
                self.authority_kind.value if self.authority_kind is not None else None
            ),
        }
        if self.booked_by_contact is not None:
            details["booked_by_contact"] = self.booked_by_contact.audit_details()
            details["acting_party_id"] = (
                str(self.acting_party_id) if self.acting_party_id is not None else None
            )
        if self.mode == "listed_contact":
            # Booking only: the subject's own record lists the sender's number (the
            # contact the business will message about this appointment); the acting
            # Party is the number's current possessor, when there is one.
            details["contact_point_id"] = str(self.contact_point_id)
            details["acting_party_id"] = (
                str(self.acting_party_id) if self.acting_party_id is not None else None
            )
        elif self.contact_point_id is not None:
            # Who acted (the Party proven by its own contact point) and, for a
            # client-to-client Representation, the grant it acted under.
            details["contact_point_id"] = str(self.contact_point_id)
            details["acting_party_id"] = str(self.acting_party_id)
            details["party_representation_id"] = (
                str(self.party_representation_id)
                if self.party_representation_id is not None
                else None
            )
        return details


async def require_subject_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    subject_party_id: UUID,
    scope_key: str,
    allow_operator_override: bool,
    inbound_contact: InboundContact | None = None,
    reservation_id: UUID | None = None,
) -> SubjectAuthorityEvidence:
    """Lock current exact-scope Party authority inside a booking mutation transaction.

    A channel-attested inbound contact is tried first, so a channel adapter that
    still holds the operator override records the holder's own authority whenever
    the holder is proven (S4). The command first records or refreshes the channel's
    possession of that WhatsApp number (E5); for an existing Reservation the contact
    that booked it may manage it (E6). Without a contact, the operator override and
    then the Principal's own Representation apply exactly as before.
    """

    if inbound_contact is not None:
        await attest_inbound_contact(
            session,
            organization_id=organization_id,
            principal_id=principal_id,
            inbound_contact=inbound_contact,
        )
        evidence = await _inbound_contact_authority(
            session,
            organization_id=organization_id,
            subject_party_id=subject_party_id,
            scope_key=scope_key,
            inbound_contact=inbound_contact,
        )
        if evidence is None and scope_key == _BOOK:
            evidence = await _listed_contact_authority(
                session,
                organization_id=organization_id,
                subject_party_id=subject_party_id,
                inbound_contact=inbound_contact,
            )
        if evidence is None and reservation_id is not None and scope_key == _MANAGE:
            evidence = await _booked_by_authority(
                session,
                organization_id=organization_id,
                reservation_id=reservation_id,
                scope_key=scope_key,
                inbound_contact=inbound_contact,
            )
        if evidence is not None:
            return evidence

    if allow_operator_override:
        return SubjectAuthorityEvidence(mode="operator", scope_key=scope_key)

    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT representation_id, authority_kind
                    FROM request_engine.lock_current_party_authority(
                        :organization_id,
                        :principal_id,
                        :subject_party_id,
                        :scope_key
                    )
                    """
                ),
                {
                    "organization_id": organization_id,
                    # Delegated mode: the HUMAN delegator's Representation counts.
                    "principal_id": representation_principal_id(organization_id, principal_id),
                    "subject_party_id": subject_party_id,
                    "scope_key": scope_key,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise SubjectAuthorityRequired(subject_party_id, scope_key)

    return SubjectAuthorityEvidence(
        mode="representation",
        scope_key=scope_key,
        representation_id=row["representation_id"],
        authority_kind=AuthorityKind(row["authority_kind"]),
    )


async def require_inbound_contact_manage_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    subject_party_id: UUID,
    reservation_id: UUID,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence:
    """The attested sender's own patient-side authority over one Reservation, or 403.

    Strict form for commands where the sender must prove themselves (a note the patient
    dictates in chat, owner decision 2026-11-24): the subject's own number, an
    ``appointments.manage`` client-to-client Representation of the subject, or the number
    that booked it (E6). No operator override and no Principal Representation fallback.
    The caller already holds the Reservation row lock.
    """

    await attest_inbound_contact(
        session,
        organization_id=organization_id,
        principal_id=principal_id,
        inbound_contact=inbound_contact,
    )
    evidence = await _inbound_contact_authority(
        session,
        organization_id=organization_id,
        subject_party_id=subject_party_id,
        scope_key=_MANAGE,
        inbound_contact=inbound_contact,
    ) or await _booked_by_authority(
        session,
        organization_id=organization_id,
        reservation_id=reservation_id,
        scope_key=_MANAGE,
        inbound_contact=inbound_contact,
    )
    if evidence is None:
        raise SubjectAuthorityRequired(subject_party_id, _MANAGE)
    return evidence


async def _inbound_contact_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    subject_party_id: UUID,
    scope_key: str,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT contact_point_id, acting_party_id, party_representation_id,
                           authority_kind
                    FROM request_engine.lock_inbound_contact_party_authority(
                        :organization_id,
                        :channel,
                        :normalized_value,
                        :subject_party_id,
                        :scope_key
                    )
                    """
                ),
                {
                    "organization_id": organization_id,
                    "channel": inbound_contact.channel,
                    "normalized_value": inbound_contact.normalized_value,
                    "subject_party_id": subject_party_id,
                    "scope_key": scope_key,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    party_representation_id = row["party_representation_id"]
    return SubjectAuthorityEvidence(
        mode="holder_contact" if party_representation_id is None else "party_representation",
        scope_key=scope_key,
        authority_kind=AuthorityKind(row["authority_kind"]),
        contact_point_id=row["contact_point_id"],
        acting_party_id=row["acting_party_id"],
        party_representation_id=party_representation_id,
    )


async def attest_inbound_contact(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    inbound_contact: InboundContact,
) -> UUID | None:
    """Record or refresh channel possession of the sender's number (E5)."""

    return cast(
        UUID | None,
        (
            await session.execute(
                text(
                    "SELECT request_engine.attest_inbound_contact_possession("
                    ":organization_id, :channel, :value, :principal_id)"
                ),
                {
                    "organization_id": organization_id,
                    "channel": inbound_contact.channel,
                    "value": inbound_contact.normalized_value,
                    "principal_id": principal_id,
                },
            )
        ).scalar_one(),
    )


async def current_possessor_party(
    session: AsyncSession, *, organization_id: UUID, inbound_contact: InboundContact
) -> UUID | None:
    """The Party that currently possesses the sender's number as its own, if any."""

    return cast(
        UUID | None,
        (
            await session.execute(
                text(
                    """
                    SELECT cp.party_id
                    FROM request_engine.party_contact_points cp
                    WHERE cp.organization_id = :organization_id
                      AND cp.channel = :channel
                      AND cp.normalized_value = :value
                      AND cp.possession_verified_at IS NOT NULL
                      AND request_engine.contact_possession_is_current(
                              cp.possession_method, cp.possession_last_attested_at)
                      AND cp.active
                      AND cp.belongs_to_party_id IS NULL
                    """
                ),
                {
                    "organization_id": organization_id,
                    "channel": inbound_contact.channel,
                    "value": inbound_contact.normalized_value,
                },
            )
        ).scalar_one_or_none(),
    )


async def _booked_by_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    reservation_id: UUID,
    scope_key: str,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    # The caller already holds the Reservation row lock; booked-by facts are immutable.
    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT booked_by_party_id
                    FROM request_engine.reservations
                    WHERE organization_id = :organization_id
                      AND id = :reservation_id
                      AND booked_by_contact_channel = :channel
                      AND booked_by_contact_value = :value
                      -- Same bound as channel possession: a booking older than 180 days
                      -- does not let a possibly recycled number manage it.
                      AND created_at > clock_timestamp() - interval '180 days'
                      -- The authority is the patient's (owner 2026-11-10): while the
                      -- patient holds a number of their own, the booker only requests.
                      AND NOT request_engine.party_holds_own_contact(
                              organization_id, subject_party_id)
                    """
                ),
                {
                    "organization_id": organization_id,
                    "reservation_id": reservation_id,
                    "channel": inbound_contact.channel,
                    "value": inbound_contact.normalized_value,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return SubjectAuthorityEvidence(
        mode="booked_by",
        scope_key=scope_key,
        acting_party_id=row["booked_by_party_id"],
        booked_by_contact=inbound_contact,
    )


async def _listed_contact_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    subject_party_id: UUID,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    """Book (only) for a Party whose own record lists the sender's number.

    «Para mi hija Ana»: the family member is registered with the number that writes, the
    contact the business will message about this appointment. Booking reveals nothing
    and changes nobody else's appointment; managing it later is E6 (booked-by) while
    the patient has no number of their own, otherwise a request to the patient (E3).
    """

    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT cp.id
                    FROM request_engine.party_contact_points cp
                    JOIN request_engine.parties subject
                      ON subject.organization_id = cp.organization_id
                     AND subject.id = cp.party_id
                    WHERE cp.organization_id = :organization_id
                      AND cp.party_id = :subject_party_id
                      AND cp.channel = :channel
                      AND cp.normalized_value = :value
                      AND cp.active
                      AND subject.active
                      -- A possession that lapsed after 180 days of silence (possibly
                      -- recycled) or that staff withdrew marks a number nobody may be
                      -- presumed to hold: it books for nobody (E5, migration 0020).
                      AND NOT request_engine.contact_value_untrusted(
                              cp.organization_id, cp.channel, cp.normalized_value)
                    ORDER BY cp.created_at, cp.id
                    LIMIT 1
                    FOR SHARE OF cp, subject
                    """
                ),
                {
                    "organization_id": organization_id,
                    "subject_party_id": subject_party_id,
                    "channel": inbound_contact.channel,
                    "value": inbound_contact.normalized_value,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return SubjectAuthorityEvidence(
        mode="listed_contact",
        scope_key=_BOOK,
        contact_point_id=row["id"],
        acting_party_id=await current_possessor_party(
            session, organization_id=organization_id, inbound_contact=inbound_contact
        ),
    )
