from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.queue.application.errors import (
    SubjectAuthorityRequired,
    TenantReferenceNotUsable,
)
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
            details["contact_point_id"] = str(self.contact_point_id)
        if self.acting_party_id is not None:
            details["acting_party_id"] = str(self.acting_party_id)
        if self.party_representation_id is not None:
            details["party_representation_id"] = str(self.party_representation_id)
        return details


async def require_subject_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    subject_party_id: UUID,
    scope_key: str,
    allow_operator_override: bool,
    lock_authority: bool = True,
    inbound_contact: InboundContact | None = None,
    queue_entry_id: UUID | None = None,
) -> SubjectAuthorityEvidence:
    """Exact-scope authority over the subject of a turn.

    With an attested inbound contact (ADR 0030, same rule as appointments): the holder
    of the sender's own number; else a client-to-client Representation of the subject
    (``appointments.book`` for ``queue.join``, ``appointments.manage`` for
    ``queue.manage``); else, to take a turn, a subject whose own record lists the
    sender's number (listed contact, join only); else, to manage an existing turn, the
    number that took it while the patient holds no number of their own (joined-by).
    """

    if inbound_contact is not None and lock_authority:
        evidence = await _holder_contact_authority(
            session,
            organization_id=organization_id,
            principal_id=principal_id,
            subject_party_id=subject_party_id,
            scope_key=scope_key,
            inbound_contact=inbound_contact,
        )
        if evidence is None and scope_key == "queue.join":
            evidence = await _listed_contact_authority(
                session,
                organization_id=organization_id,
                subject_party_id=subject_party_id,
                inbound_contact=inbound_contact,
            )
        if evidence is None and scope_key == "queue.manage" and queue_entry_id is not None:
            evidence = await _joined_by_authority(
                session,
                organization_id=organization_id,
                queue_entry_id=queue_entry_id,
                subject_party_id=subject_party_id,
                inbound_contact=inbound_contact,
            )
        if evidence is not None:
            return evidence
    if allow_operator_override:
        subject_exists = (
            await session.execute(
                text(
                    """
                    SELECT 1
                    FROM request_engine.parties
                    WHERE organization_id = :organization_id
                      AND id = :subject_party_id
                    """
                ),
                {
                    "organization_id": organization_id,
                    "subject_party_id": subject_party_id,
                },
            )
        ).scalar_one_or_none()
        if subject_exists is None:
            raise TenantReferenceNotUsable("subject_party_id", subject_party_id)
        return SubjectAuthorityEvidence(mode="operator", scope_key=scope_key)

    function_name = (
        "request_engine.lock_current_party_authority"
        if lock_authority
        else "request_engine.resolve_current_party_authority"
    )
    query = text(
        f"""
        SELECT representation_id, authority_kind
        FROM {function_name}(
            :organization_id,
            :principal_id,
            :subject_party_id,
            :scope_key
        )
        """
    )
    row = (
        (
            await session.execute(
                query,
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


async def _holder_contact_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    subject_party_id: UUID,
    scope_key: str,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    """E9: the attested sender currently possesses the subject's own number.

    Like an appointment command, the command first records or refreshes channel
    possession of the sender's WhatsApp number (E5); only the holder path applies.
    """

    params = {
        "organization_id": organization_id,
        "channel": inbound_contact.channel,
        "value": inbound_contact.normalized_value,
    }
    await session.execute(
        text(
            "SELECT request_engine.attest_inbound_contact_possession("
            ":organization_id, :channel, :value, :principal_id)"
        ),
        {**params, "principal_id": principal_id},
    )
    row = (
        (
            await session.execute(
                text(
                    """
                    SELECT contact_point_id, acting_party_id, party_representation_id,
                           authority_kind
                    FROM request_engine.lock_inbound_contact_party_authority(
                        :organization_id, :channel, :value, :subject_party_id, :scope_key
                    )
                    """
                ),
                {**params, "subject_party_id": subject_party_id, "scope_key": scope_key},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    if row["party_representation_id"] is not None:
        # Only queue.join / queue.manage reach a Representation (migration 0053).
        return SubjectAuthorityEvidence(
            mode="party_representation",
            scope_key=scope_key,
            authority_kind=AuthorityKind(row["authority_kind"]),
            contact_point_id=row["contact_point_id"],
            acting_party_id=row["acting_party_id"],
            party_representation_id=row["party_representation_id"],
        )
    return SubjectAuthorityEvidence(
        mode="holder_contact",
        scope_key=scope_key,
        authority_kind=AuthorityKind.SELF,
        contact_point_id=row["contact_point_id"],
    )


async def _listed_contact_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    subject_party_id: UUID,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    """Take a turn (only) for a Party whose own record lists the sender's number.

    A turn for my daughter Ana: like ``appointments_book`` (T0), the family member is
    registered with the number that writes. A lapsed (possibly recycled) number takes
    turns for nobody. It never manages by itself (see joined-by).
    """

    row = (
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
                   AND cp.channel = :channel AND cp.normalized_value = :value
                   AND cp.active AND subject.active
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
    ).first()
    if row is None:
        return None
    return SubjectAuthorityEvidence(
        mode="listed_contact", scope_key="queue.join", contact_point_id=row[0]
    )


async def _joined_by_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    queue_entry_id: UUID,
    subject_party_id: UUID,
    inbound_contact: InboundContact,
) -> SubjectAuthorityEvidence | None:
    """Manage a turn the sender's number took, while the patient has no own number.

    Same narrowing as the booked-by rule of appointments (T1): an adult with their own
    WhatsApp decides about their own turn.
    """

    row = (
        await session.execute(
            text(
                """
                SELECT cp.id
                  FROM request_engine.queue_entries e
                  JOIN request_engine.party_contact_points cp
                    ON cp.organization_id = e.organization_id
                   AND cp.id = e.joined_contact_point_id
                 WHERE e.organization_id = :organization_id AND e.id = :entry_id
                   AND e.subject_party_id = :subject_party_id
                   AND cp.channel = :channel AND cp.normalized_value = :value
                   AND e.created_at > clock_timestamp() - interval '180 days'
                   AND NOT request_engine.party_holds_own_contact(
                           e.organization_id, e.subject_party_id)
                """
            ),
            {
                "organization_id": organization_id,
                "entry_id": queue_entry_id,
                "subject_party_id": subject_party_id,
                "channel": inbound_contact.channel,
                "value": inbound_contact.normalized_value,
            },
        )
    ).first()
    if row is None:
        return None
    return SubjectAuthorityEvidence(
        mode="joined_by", scope_key="queue.manage", contact_point_id=row[0]
    )
