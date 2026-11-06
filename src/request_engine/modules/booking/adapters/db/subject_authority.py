from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.booking.application.errors import SubjectAuthorityRequired
from request_engine.modules.booking.contracts.arrival_estimates import ArrivalEstimateSource
from request_engine.modules.tenancy.contracts.authority import AuthorityKind
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class SubjectAuthorityEvidence:
    mode: str
    scope_key: str
    representation_id: UUID | None = None
    authority_kind: AuthorityKind | None = None
    contact_point_id: UUID | None = None
    acting_party_id: UUID | None = None
    party_representation_id: UUID | None = None

    def derived_source_kind(self) -> ArrivalEstimateSource:
        if self.mode == "operator":
            return ArrivalEstimateSource.OPERATOR
        return ArrivalEstimateSource.CUSTOMER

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
        if self.contact_point_id is not None:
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
) -> SubjectAuthorityEvidence:
    """Lock current exact-scope Party authority inside a booking mutation transaction.

    A channel-attested inbound contact is tried first, so a channel adapter that
    still holds the operator override records the holder's own authority whenever
    the holder is proven (S4). Without one, the operator override and then the
    Principal's own Representation apply exactly as before.
    """

    if inbound_contact is not None:
        evidence = await _inbound_contact_authority(
            session,
            organization_id=organization_id,
            subject_party_id=subject_party_id,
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
                    "principal_id": principal_id,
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
