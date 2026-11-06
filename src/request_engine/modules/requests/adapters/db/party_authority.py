from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.requests.application.errors import RequestPartyAuthorityRequired
from request_engine.modules.tenancy.contracts.authority import AuthorityKind
from request_engine.platform.security.inbound_contact import InboundContact


@dataclass(frozen=True, slots=True)
class RequestPartyAuthorityEvidence:
    mode: str
    scope_key: str
    representation_id: UUID | None = None
    authority_kind: AuthorityKind | None = None
    contact_point_id: UUID | None = None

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
        return details


async def require_requester_authority(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    requester_party_id: UUID | None,
    scope_key: str,
    allow_operator_override: bool,
    lock_authority: bool = True,
    inbound_contact: InboundContact | None = None,
) -> RequestPartyAuthorityEvidence:
    """Authorize one Request operation against its requester authority anchor.

    Mutations lock the current exact-scope Representation and its Principal/Party
    endpoints by default so a concurrent revoke/deactivation serializes after the
    already-authorized command. Read callers explicitly opt out of those locks.
    """

    if inbound_contact is not None and requester_party_id is not None and lock_authority:
        evidence = await _holder_contact_authority(
            session,
            organization_id=organization_id,
            principal_id=principal_id,
            requester_party_id=requester_party_id,
            scope_key=scope_key,
            inbound_contact=inbound_contact,
        )
        if evidence is not None:
            return evidence
    if allow_operator_override:
        return RequestPartyAuthorityEvidence(mode="operator", scope_key=scope_key)
    if requester_party_id is None:
        raise RequestPartyAuthorityRequired(None, scope_key)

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
            :requester_party_id,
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
                    "requester_party_id": requester_party_id,
                    "scope_key": scope_key,
                },
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise RequestPartyAuthorityRequired(requester_party_id, scope_key)

    return RequestPartyAuthorityEvidence(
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
    requester_party_id: UUID,
    scope_key: str,
    inbound_contact: InboundContact,
) -> RequestPartyAuthorityEvidence | None:
    """E8: the attested sender currently possesses the requester's own number.

    Like an appointment command, a submit first records or refreshes channel possession
    of the sender's WhatsApp number (E5); only the holder path applies to Requests.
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
                    SELECT contact_point_id, party_representation_id
                    FROM request_engine.lock_inbound_contact_party_authority(
                        :organization_id, :channel, :value, :requester_party_id, :scope_key
                    )
                    """
                ),
                {**params, "requester_party_id": requester_party_id, "scope_key": scope_key},
            )
        )
        .mappings()
        .first()
    )
    if row is None or row["party_representation_id"] is not None:
        return None
    return RequestPartyAuthorityEvidence(
        mode="holder_contact",
        scope_key=scope_key,
        authority_kind=AuthorityKind.SELF,
        contact_point_id=row["contact_point_id"],
    )
