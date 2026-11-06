from typing import cast
from uuid import UUID

from sqlalchemy import text

from request_engine.platform.db.session import SessionFactory, tenant_transaction
from request_engine.platform.security.inbound_contact import InboundContact


class PostgresInboundContactAttestation:
    """Channel possession of a WhatsApp number after a registration from it (E5).

    Runs after the registration committed, in its own transaction: the attestation
    rule (``request_engine.attest_inbound_contact_possession``) is idempotent and is
    applied again by the next attested appointment command if this step is lost.
    """

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    async def attest(
        self, *, organization_id: UUID, principal_id: UUID, contact: InboundContact
    ) -> UUID | None:
        async with tenant_transaction(self._session_factory, organization_id) as session:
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
                            "channel": contact.channel,
                            "value": contact.normalized_value,
                            "principal_id": principal_id,
                        },
                    )
                ).scalar_one(),
            )
