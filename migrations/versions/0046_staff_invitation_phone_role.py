"""Staff invitations by phone with an intended role, applied atomically at acceptance (ADR 0023).

Owner request (2026-11-13): the owner invites a new person from WhatsApp ("invite +1 809 …
as receptionist"). The acceptance proof stays the one-time link; the email becomes optional
for link delivery, the phone is recorded for display/sharing, and the role travels with the
invitation.

* ``staff_invitations``: ``email`` nullable (still required for email delivery),
  ``recipient_phone_e164``, ``intended_capabilities text[]`` (<= 128, distinct) and
  ``capabilities_outcome`` (``applied | dropped``, set only on acceptance of an invitation
  that carried capabilities).
* ``guard_staff_invitation`` (row guard): on insert the intended capabilities must be
  distinct and within the inviter's ceiling (active ``staff.manage_authority`` plus each
  capability as an active delegable tenant_control/operational grant, the same rule as
  ``replace_staff_authority``); phone and capabilities are immutable afterwards.
* ``materialize_invited_staff``: re-validates the ceiling against the inviter's CURRENT
  grants (locked FOR SHARE) in the acceptance transaction. All held -> insert the grants
  (non-delegable, granted_by = inviter, provenance ``staff_invitation``) with the
  membership: ``applied``. Otherwise -> zero grants: ``dropped``. Never a partial role.
* ``staff_invitation_proposals`` (ADR 0019): same optional phone and capabilities, email
  nullable (email or phone required), pending uniqueness per phone, immutable fields, and
  an approval must link an invitation carrying the same contact and capabilities.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (staff invitations, proposals, grants).
* Guarantees: new INV-STAFF-INVITATION-ROLE-001; INV-STAFF-INVITATION-LINK-001,
  INV-STAFF-INVITATION-PROPOSAL-001, INV-IDENTITY-TOPOLOGY-GATE-001 preserved (acceptance
  keeps its topology-share-first order; grants are written after the existing locks).
* Change class: CONTROLLED additive; existing rows get ``'{}'`` capabilities; no backfill.
* Locks: acceptance adds inviter grants FOR SHARE after the existing invitation locks.
* Roll-forward only. Functions re-created from installed text through unique anchors.
* Falsification: tests/db/test_staff_invitation_roles.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0046_staff_invitation_phone_role"
down_revision: str | None = "0045_webauthn_action_proofs"
branch_labels: str | None = None
depends_on: str | None = None

_GUARD = "request_engine.guard_staff_invitation()"
_MATERIALIZE = "request_cmd.materialize_invited_staff(uuid,text,uuid,uuid,uuid,uuid,uuid,uuid)"
_PROPOSAL_GUARD = "request_engine.guard_staff_invitation_proposal()"

_CEILING_VIOLATION = """(
                    NOT EXISTS (
                        SELECT 1 FROM request_engine.principal_authority_grants g
                         WHERE g.organization_id = NEW.organization_id
                           AND g.principal_id = NEW.invited_by_principal_id
                           AND g.capability_key = 'staff.manage_authority'
                           AND g.status = 'active')
                    OR EXISTS (
                        SELECT 1 FROM unnest(NEW.intended_capabilities) AS cap
                         WHERE NOT EXISTS (
                            SELECT 1 FROM request_engine.principal_authority_grants g
                             WHERE g.organization_id = NEW.organization_id
                               AND g.principal_id = NEW.invited_by_principal_id
                               AND g.capability_key = cap AND g.status = 'active'
                               AND g.delegable
                               AND g.authority_plane IN ('tenant_control','operational'))))"""

_SCHEMA = r"""
ALTER TABLE request_engine.staff_invitations
    ALTER COLUMN email DROP NOT NULL,
    ADD COLUMN recipient_phone_e164 text,
    ADD COLUMN intended_capabilities text[] DEFAULT '{}'::text[] NOT NULL,
    ADD COLUMN capabilities_outcome text,
    ADD CONSTRAINT staff_invitations_email_or_link_check
        CHECK (email IS NOT NULL OR delivery_channel = 'link'),
    ADD CONSTRAINT staff_invitations_phone_check
        CHECK (recipient_phone_e164 IS NULL OR recipient_phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
    ADD CONSTRAINT staff_invitations_intended_capabilities_check
        CHECK (cardinality(intended_capabilities) <= 128
               AND array_position(intended_capabilities, NULL) IS NULL),
    ADD CONSTRAINT staff_invitations_capabilities_outcome_check
        CHECK ((capabilities_outcome IS NULL OR capabilities_outcome IN ('applied','dropped'))
               AND ((status = 'accepted' AND cardinality(intended_capabilities) > 0)
                    = (capabilities_outcome IS NOT NULL)));

ALTER TABLE request_engine.staff_invitation_proposals
    ALTER COLUMN email DROP NOT NULL,
    ADD COLUMN recipient_phone_e164 text,
    ADD COLUMN intended_capabilities text[] DEFAULT '{}'::text[] NOT NULL,
    ADD CONSTRAINT staff_invitation_proposals_contact_check
        CHECK (email IS NOT NULL OR recipient_phone_e164 IS NOT NULL),
    ADD CONSTRAINT staff_invitation_proposals_phone_check
        CHECK (recipient_phone_e164 IS NULL OR recipient_phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
    ADD CONSTRAINT staff_invitation_proposals_intended_capabilities_check
        CHECK (cardinality(intended_capabilities) <= 128
               AND array_position(intended_capabilities, NULL) IS NULL);
CREATE UNIQUE INDEX staff_invitation_proposals_pending_phone_uq
    ON request_engine.staff_invitation_proposals (organization_id, recipient_phone_e164)
    WHERE status = 'pending' AND recipient_phone_e164 IS NOT NULL;
"""


def _replace_function_text(signature: str, replacements: tuple[tuple[str, str], ...]) -> None:
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    for old, new in replacements:
        if definition.count(old) != 1:
            raise RuntimeError(f"Expected unique migration anchor in {signature}: {old}")
        definition = definition.replace(old, new, 1)
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    op.get_bind().exec_driver_sql(_SCHEMA.replace("%", "%%"))
    _replace_function_text(
        _GUARD,
        (
            (
                "                    RAISE EXCEPTION 'Invalid invitation creation' USING ERRCODE ="
                " '42501';\n                END IF;\n",
                "                    RAISE EXCEPTION 'Invalid invitation creation' USING ERRCODE ="
                " '42501';\n                END IF;\n"
                "                -- 0046: intended role must be distinct and within the inviter's\n"
                "            -- current delegable ceiling (same rule as replace_staff_authority).\n"
                "                IF cardinality(NEW.intended_capabilities) <> cardinality(ARRAY(\n"
                "                    SELECT DISTINCT unnest(NEW.intended_capabilities))) THEN\n"
                "                    RAISE EXCEPTION 'Intended staff authority is invalid'"
                " USING ERRCODE = '22023';\n"
                "                END IF;\n"
                "                IF cardinality(NEW.intended_capabilities) > 0 AND "
                + _CEILING_VIOLATION
                + " THEN\n"
                "                    RAISE EXCEPTION 'Intended staff authority exceeds the"
                " inviter ceiling' USING ERRCODE = '42501';\n"
                "                END IF;\n",
            ),
            (
                "(NEW.id,NEW.organization_id,NEW.email,",
                "(NEW.id,NEW.organization_id,NEW.email,NEW.recipient_phone_e164,"
                "NEW.intended_capabilities,",
            ),
            (
                "(OLD.id,OLD.organization_id,OLD.email,",
                "(OLD.id,OLD.organization_id,OLD.email,OLD.recipient_phone_e164,"
                "OLD.intended_capabilities,",
            ),
        ),
    )
    _replace_function_text(
        _MATERIALIZE,
        (
            (
                "DECLARE v_invitation request_engine.staff_invitations%ROWTYPE; v_anchor uuid;",
                "DECLARE v_invitation request_engine.staff_invitations%ROWTYPE; v_anchor uuid;\n"
                "            v_outcome text; v_ceiling_ok boolean;",
            ),
            (
                "            UPDATE request_engine.staff_invitations SET status='accepted',",
                "            -- 0046: apply the intended role atomically after re-validating the\n"
                "            -- inviter's CURRENT ceiling; otherwise zero grants ('dropped').\n"
                "            IF cardinality(v_invitation.intended_capabilities) > 0 THEN\n"
                "                PERFORM 1 FROM request_engine.principal_authority_grants g\n"
                "                  WHERE g.organization_id = v_invitation.organization_id\n"
                "                    AND g.principal_id = v_invitation.invited_by_principal_id\n"
                "                    AND g.status = 'active' ORDER BY g.id FOR SHARE;\n"
                "                v_ceiling_ok := EXISTS (\n"
                "                    SELECT 1 FROM request_engine.principal_authority_grants g\n"
                "                     WHERE g.organization_id = v_invitation.organization_id\n"
                "                       AND g.principal_id = v_invitation.invited_by_principal_id\n"
                "                       AND g.capability_key = 'staff.manage_authority'\n"
                "                       AND g.status = 'active')\n"
                "                  AND NOT EXISTS (\n"
                "                    SELECT 1 FROM unnest(v_invitation.intended_capabilities) cap\n"
                "                     WHERE NOT EXISTS (\n"
                "                       SELECT 1 FROM request_engine.principal_authority_grants g\n"
                "                         WHERE g.organization_id = v_invitation.organization_id\n"
                "                       AND g.principal_id = v_invitation.invited_by_principal_id\n"
                "                           AND g.capability_key = cap AND g.status = 'active'\n"
                "                           AND g.delegable\n"
                "                    AND g.authority_plane IN ('tenant_control','operational')));\n"
                "                IF v_ceiling_ok THEN\n"
                "                    INSERT INTO request_engine.principal_authority_grants(\n"
                "                   organization_id,principal_id,principal_plane,authority_plane,\n"
                "                        capability_key,delegable,granted_by_principal_id,\n"
                "                        provenance_kind,provenance_reference)\n"
                "                    SELECT DISTINCT ON (g.capability_key)\n"
                "                        v_invitation.organization_id,p_principal,'tenant',\n"
                "                        g.authority_plane,g.capability_key,false,\n"
                "                        v_invitation.invited_by_principal_id,'staff_invitation',\n"
                "                        v_invitation.provenance_reference\n"
                "                      FROM request_engine.principal_authority_grants g\n"
                "                     WHERE g.organization_id = v_invitation.organization_id\n"
                "                       AND g.principal_id = v_invitation.invited_by_principal_id\n"
                "                  AND g.capability_key = ANY(v_invitation.intended_capabilities)\n"
                "                       AND g.status = 'active' AND g.delegable\n"
                "                       AND g.authority_plane IN ('tenant_control','operational')\n"
                "                     ORDER BY g.capability_key, g.id;\n"
                "                    v_outcome := 'applied';\n"
                "                ELSE\n"
                "                    v_outcome := 'dropped';\n"
                "                END IF;\n"
                "            END IF;\n"
                "            UPDATE request_engine.staff_invitations SET status='accepted',"
                "capabilities_outcome=v_outcome,",
            ),
            (
                "'provenance_reference',v_invitation.provenance_reference));",
                "'provenance_reference',v_invitation.provenance_reference)\n"
                "                || CASE WHEN v_outcome IS NULL THEN '{}'::jsonb ELSE\n"
                "                   jsonb_build_object('intended_capabilities_outcome',v_outcome,\n"
                "           'intended_capabilities',to_jsonb(v_invitation.intended_capabilities))\n"
                "                END);",
            ),
        ),
    )
    _replace_function_text(
        _PROPOSAL_GUARD,
        (
            (
                "(NEW.id,NEW.organization_id,NEW.email,",
                "(NEW.id,NEW.organization_id,NEW.email,NEW.recipient_phone_e164,"
                "NEW.intended_capabilities,",
            ),
            (
                "(OLD.id,OLD.organization_id,OLD.email,",
                "(OLD.id,OLD.organization_id,OLD.email,OLD.recipient_phone_e164,"
                "OLD.intended_capabilities,",
            ),
            (
                "AND i.email = NEW.email AND",
                "AND i.email IS NOT DISTINCT FROM NEW.email"
                " AND i.recipient_phone_e164 IS NOT DISTINCT FROM NEW.recipient_phone_e164"
                " AND i.intended_capabilities = NEW.intended_capabilities AND",
            ),
        ),
    )


def downgrade() -> None:
    raise NotImplementedError("0046_staff_invitation_phone_role is roll-forward only")
