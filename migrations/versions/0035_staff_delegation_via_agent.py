"""Staff act through the business AGENT with their own delegated authority (E1).

Owner request (2026-11-12, `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md`
§1-§2): every staff member (not only the owner) connects their WhatsApp; the business
AGENT then acts for that person with exactly that person's current operational
authority (``X-RE-Delegation-ID``), never more and never unioned with the agent's own.

Two changes:

1. ``request_engine.create_delegation``: when the delegate is a tenant AGENT Principal and
   the delegator is a HUMAN, the ceiling is the delegator's *active operational* grants;
   ``delegable`` is no longer required on that path. ``delegable`` governs granting
   authority to another Principal (staff/agent authority replacement); a delegation to
   the business agent lets the agent act for that same person, bounded by expiry,
   revocation and the per-request intersection with the person's current grants
   (`docs/architecture/staff-delegation-via-agent.md`). Staff authority is written
   non-delegable, so without this a receptionist could never connect. Every other
   delegate keeps the original delegable-only ceiling.
2. ``audit_records`` gains a BEFORE INSERT trigger: when the transaction runs under a
   delegation (``request_engine.delegation_id`` set by the application with the rest of
   the actor provenance), the record's ``correlation_data`` names the delegation and the
   delegator, read from the delegation row itself (which must name the authenticated
   AGENT in this tenant), so every audited delegated command records both principals.
   A mismatched delegation fails closed (``42501``).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (delegation); audit is platform provenance.
* Guarantees: INV-AUTHORITY-001 (intersection, never union), delegation fail-closed,
  audit provenance completeness. No authority is granted by the migration.
* Change class: CONTROLLED. One definer function re-created from its installed text
  through unique anchors (ownership/ACL preserved); one new INVOKER trigger function and
  trigger. No table, privilege or role change; no backfill.
* Locks: create_delegation keeps its grant ``FOR SHARE`` reads; the new predicate reads
  the two Principal rows without locking (kind/plane are immutable).
* Roll-forward only; downgrade refused.
* Falsification: tests/e2e/test_staff_delegation_via_agent_http.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0035_staff_delegation_via_agent"
down_revision: str | None = "0034_tenant_controller_v17"
branch_labels: str | None = None
depends_on: str | None = None

_CREATE = (
    "request_engine.create_delegation"
    "(uuid,uuid,uuid,text,text[],timestamp with time zone,timestamp with time zone,text)"
)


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
    _replace_function_text(
        _CREATE,
        (
            (
                "            v_plane text;\n",
                "            v_plane text;\n            v_agent_delegate boolean;\n",
            ),
            (
                "            FOR v_capability IN\n",
                "            -- A HUMAN delegating to the business AGENT shares their own current\n"
                "            -- operational authority (delegable not required); see 0035.\n"
                "            v_agent_delegate := EXISTS (\n"
                "                SELECT 1\n"
                "                  FROM request_engine.principals delegate_principal\n"
                "                  JOIN request_engine.principals delegator_principal\n"
                "                    ON delegator_principal.organization_id = v_org_id\n"
                "                   AND delegator_principal.id = v_actor_id\n"
                "                   AND delegator_principal.principal_kind = 'human'\n"
                "                   AND delegator_principal.principal_plane = 'tenant'\n"
                "                   AND delegator_principal.active\n"
                "                 WHERE delegate_principal.organization_id = v_org_id\n"
                "                   AND delegate_principal.id = p_delegate_principal_id\n"
                "                   AND delegate_principal.principal_kind = 'agent'\n"
                "                   AND delegate_principal.principal_plane = 'tenant'\n"
                "            );\n"
                "            FOR v_capability IN\n",
            ),
            (
                "                   AND delegable\n",
                "                   AND (delegable OR v_agent_delegate)\n",
            ),
        ),
    )
    op.execute(
        """
        CREATE FUNCTION request_engine.audit_record_delegation_provenance()
            RETURNS trigger
            LANGUAGE plpgsql
            SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
        AS $$
        DECLARE
            v_delegation uuid := CAST(
                NULLIF(current_setting('request_engine.delegation_id', true), '') AS uuid
            );
            v_agent uuid := CAST(
                NULLIF(current_setting('request_engine.authenticated_principal_id', true), '')
                AS uuid
            );
            v_delegator uuid;
        BEGIN
            IF v_delegation IS NULL THEN
                RETURN NEW;
            END IF;
            SELECT d.delegator_principal_id
              INTO v_delegator
              FROM request_engine.delegations d
             WHERE d.id = v_delegation
               AND d.organization_id = NEW.organization_id
               AND d.delegate_principal_id = v_agent;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Delegated audit provenance does not match a delegation'
                    USING ERRCODE = '42501';
            END IF;
            NEW.correlation_data := NEW.correlation_data || jsonb_build_object(
                'delegation_id', v_delegation,
                'delegator_principal_id', v_delegator
            );
            RETURN NEW;
        END
        $$;
        ALTER FUNCTION request_engine.audit_record_delegation_provenance()
            OWNER TO request_engine_schema_owner;
        REVOKE ALL ON FUNCTION request_engine.audit_record_delegation_provenance() FROM PUBLIC;
        CREATE TRIGGER audit_records_delegation_provenance
            BEFORE INSERT ON request_engine.audit_records
            FOR EACH ROW EXECUTE FUNCTION request_engine.audit_record_delegation_provenance();
        """
    )


def downgrade() -> None:
    raise RuntimeError("delegation authority and audit provenance roll forward only")
