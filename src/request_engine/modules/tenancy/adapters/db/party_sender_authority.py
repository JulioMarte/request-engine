"""Who may record identity data for a Party from a chat (owner decision 2026-11-24).

A channel adapter (the WhatsApp assistant) forwards the sender's attested number in
``X-RE-Inbound-Contact`` when the patient types or photographs their cédula or insurance
card. The engine, not the adapter, decides whether that sender may write on the named
Party. Inside the command transaction, before the Party row is locked ``FOR UPDATE``:

1. E5: the command first records or refreshes the channel's possession of the number;
2. ``holder_contact``: the Party currently possesses the sender's number as its own;
3. ``party_representation``: the Party the number belongs to holds an active, current
   client-to-client Representation of the target for ``appointments.book`` or
   ``appointments.manage`` (a staff-registered guardian or a holder-authorized contact);
4. ``listed_contact``: the target's own record lists the sender's number (a child
   registered with the mother's number) and the target holds no number of its own; while
   the patient holds one, the authority is the patient's.

Anything else is ``HolderContactRequired`` (403 ``holder_contact_required``). Only the
contact point and Representation rows are locked here (``FOR SHARE``), never the target
Party: the caller's ``FOR UPDATE`` on it follows, the same order as ``parties.rename``,
so two writes from one chat for one Party serialize instead of deadlocking.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from request_engine.modules.tenancy.application.errors import HolderContactRequired
from request_engine.platform.security.inbound_contact import InboundContact

_ATTEST_SQL = text(
    "SELECT request_engine.attest_inbound_contact_possession("
    ":organization_id, :channel, :value, :principal_id)"
)
_POSSESSED = """
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
"""
_HOLDER_SQL = text(
    f"""
    SELECT cp.id
    FROM request_engine.party_contact_points cp
    WHERE cp.organization_id = :organization_id
      AND cp.party_id = :party_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      {_POSSESSED}
    FOR SHARE OF cp
    """
)
_REPRESENTATIVE_SQL = text(
    f"""
    SELECT pr.id
    FROM request_engine.party_contact_points cp
    JOIN request_engine.parties representative
      ON representative.organization_id = cp.organization_id
     AND representative.id = cp.party_id
    JOIN request_engine.party_representations pr
      ON pr.organization_id = cp.organization_id
     AND pr.representative_party_id = cp.party_id
    WHERE cp.organization_id = :organization_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      {_POSSESSED}
      AND representative.active
      AND pr.represented_party_id = :party_id
      AND pr.scope_key IN ('appointments.book', 'appointments.manage')
      AND pr.status = 'active'
      AND pr.valid_from <= clock_timestamp()
      AND pr.valid_until > clock_timestamp()
    ORDER BY pr.created_at, pr.id
    LIMIT 1
    FOR SHARE OF cp, representative, pr
    """
)
_LISTED_SQL = text(
    """
    SELECT cp.id
    FROM request_engine.party_contact_points cp
    WHERE cp.organization_id = :organization_id
      AND cp.party_id = :party_id
      AND cp.channel = :channel
      AND cp.normalized_value = :value
      AND cp.active
      -- A lapsed or withdrawn possession marks a number nobody may be presumed to hold.
      AND NOT request_engine.contact_value_untrusted(
              cp.organization_id, cp.channel, cp.normalized_value)
      AND NOT request_engine.party_holds_own_contact(cp.organization_id, cp.party_id)
    ORDER BY cp.created_at, cp.id
    LIMIT 1
    FOR SHARE OF cp
    """
)
_RULES = (
    ("holder_contact", _HOLDER_SQL),
    ("party_representation", _REPRESENTATIVE_SQL),
    ("listed_contact", _LISTED_SQL),
)


async def require_sender_may_record_for(
    session: AsyncSession,
    *,
    organization_id: UUID,
    principal_id: UUID,
    party_id: UUID,
    contact: InboundContact,
) -> dict[str, object]:
    """Return the audit evidence of the first rule that admits the sender, or fail."""

    params: dict[str, object] = {
        "organization_id": organization_id,
        "channel": contact.channel,
        "value": contact.normalized_value,
    }
    await session.execute(_ATTEST_SQL, {**params, "principal_id": principal_id})
    for mode, statement in _RULES:
        row = (await session.execute(statement, {**params, "party_id": party_id})).first()
        if row is not None:
            return {
                "sender_authority": mode,
                "evidence_id": str(row[0]),
                "inbound_contact": contact.audit_details(),
            }
    raise HolderContactRequired()


__all__ = ["require_sender_may_record_for"]
