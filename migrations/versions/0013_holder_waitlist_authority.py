"""Holder authority for the waitlist from an attested inbound contact (E9).

Product need (``request-engine-agent/docs/plan-mejoras-agentes.md`` point 3, owner approved
2026-11-06): "no hay hasta febrero" -> "¿le aviso si se libera algo antes?". The WhatsApp
assistant joins, leaves, accepts and declines waitlist offers for the customer it talks
to with the customer's own authority instead of ``waitlist.subject_override``.

Change: ``request_engine.lock_inbound_contact_party_authority`` is replaced so the
**holder** path also accepts the exact scopes ``waitlist.join`` and ``waitlist.manage``.
The client-to-client Representation path stays limited to appointment scopes.

Schema-change checklist (migrations/AGENTS.md): owner Tenancy (Party authority), consumed
by Queue/Waitlist inside its command transactions; guarantees INV-AUTHORITY-001,
INV-CONTACT-POSSESSION-001 and the new INV-HOLDER-WAITLIST-AUTHORITY-001; CONTROLLED
function replacement with the same signature, grants and FOR SHARE locks; no table, role
or RLS change; roll-forward only. Falsification: tests/e2e/test_holder_waitlist_http.py.
"""

from alembic import op

revision: str = "0013_holder_waitlist_authority"
down_revision: str | None = "0012_holder_request_authority"
branch_labels: str | None = None
depends_on: str | None = None

_FUNCTION = """
CREATE OR REPLACE FUNCTION request_engine.lock_inbound_contact_party_authority(
    p_organization_id uuid,
    p_channel text,
    p_normalized_value text,
    p_subject_party_id uuid,
    p_scope_key text
) RETURNS TABLE(
    contact_point_id uuid,
    acting_party_id uuid,
    party_representation_id uuid,
    authority_kind text
)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- S4/E8: a channel-attested inbound contact is authority only through a current
-- possession of a contact point that belongs to its own active Party (staff possession,
-- or channel possession attested within 180 days). Holder: that Party is the subject,
-- for appointment scopes, requests.submit and waitlist.join/manage.
-- Representative: that Party holds an
-- active, currently valid, exact-scope client-to-client Representation of the active
-- subject (appointment scopes only, by table CHECK). Never a chain.
BEGIN
    IF p_scope_key NOT IN ('appointments.book', 'appointments.manage', 'requests.submit',
                           'waitlist.join', 'waitlist.manage') THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, NULL::uuid, 'self'::text
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties holder
            ON holder.organization_id = cp.organization_id
           AND holder.id = cp.party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND cp.party_id = p_subject_party_id
           AND holder.active
         FOR SHARE OF cp, holder;
    IF FOUND OR p_scope_key NOT IN ('appointments.book', 'appointments.manage') THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, pr.id, pr.authority_kind
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties representative
            ON representative.organization_id = cp.organization_id
           AND representative.id = cp.party_id
          JOIN request_engine.party_representations pr
            ON pr.organization_id = cp.organization_id
           AND pr.representative_party_id = cp.party_id
          JOIN request_engine.parties subject
            ON subject.organization_id = pr.organization_id
           AND subject.id = pr.represented_party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND representative.active
           AND pr.represented_party_id = p_subject_party_id
           AND pr.scope_key = p_scope_key
           AND pr.status = 'active'
           AND pr.valid_from <= clock_timestamp()
           AND pr.valid_until > clock_timestamp()
           AND subject.active
         FOR SHARE OF cp, representative, pr, subject;
END
$$;
"""


def upgrade() -> None:
    op.execute(_FUNCTION)


def downgrade() -> None:
    raise RuntimeError("authority function changes roll forward")
