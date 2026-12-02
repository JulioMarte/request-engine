"""Let a HUMAN agent manager grant a business AGENT exact operational Representation scopes.

Business need (owner, 2026-11-08): the per-business WhatsApp assistant (an engine
Principal of kind AGENT) configures the business after the owner confirms each change
in the chat: hours, hours exceptions, holidays, offerings, prices, profile/contacts
and provider blocks. Configuration owners require the configuration capability AND an
exact active ``operations.manage_*`` Representation of the business Party
(INV-AUTHORITY-001). Until now no path could give an AGENT a Representation: staff
delegation (0005) requires a HUMAN target and ``organization.bootstrap`` only
self-issues. This migration adds the narrow owner write behind the Tenancy operation
``agent_manage_representations`` (capability ``agent.manage_authority``).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (agent authority / Party Representation).
* Guarantees: INV-AUTHORITY-001, INV-TENANT-001, INV-PRIVILEGE-001,
  INV-STAFF-REPRESENTATION-001 (unchanged for HUMAN staff), INV-AGENT-RISK-001 and
  the new INV-AGENT-REPRESENTATION-001.
* Change class: CONTROLLED additive. No table, column, role or RLS change. Two new
  SECURITY DEFINER functions granted only to ``request_engine_app``:
  ``request_cmd.lock_agent_representation_manager`` (re-asserts the current HUMAN
  manager before an idempotency receipt is replayed) and
  ``request_engine.replace_agent_representations``. The existing
  ``request_engine.transition_agent_profile`` is re-created from its installed text
  through one unique anchor so terminal revocation also revokes the agent's
  Representations (same signature, owner and ACL).
* The HUMAN-target gate of ``replace_staff_representations`` is NOT relaxed: the
  AGENT path is a separate function whose target must be an AGENT Principal of the
  same Organization with a ``pending`` or ``active`` agent profile (the same
  lifecycle rule as ``replace_agent_authority``; a pending agent cannot authenticate,
  and ``lock_current_party_authority`` still requires an active Principal at use).
* Scope vocabulary for agents is closed and narrower than staff:
  ``operations.manage_profile``, ``operations.manage_supply``,
  ``operations.manage_terms``. ``operations.manage_discovery`` and anything that
  confers authority over Representations are refused (22023).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: Python validates and acquires idempotency, then
  ``lock_agent_representation_manager`` re-asserts the manager before any replay.
  The writer uses the proven lock order of ``replace_staff_representations``: shared
  identity-topology gate, tenant staff root, current HUMAN ``agent.manage_authority``
  manager (actor Principal/membership/grant FOR SHARE), agent profile FOR SHARE,
  agent Principal FOR UPDATE (exact authority revision), authority Party FOR SHARE,
  the actor's delegable Representation rows FOR SHARE, then writes agent rows (their
  trigger bumps the already locked agent Principal, invalidating cached authority).
* Ceiling: each added scope requires the actor to hold an active, currently valid,
  delegable Representation of the same Party and scope. Rows written here are never
  delegable (an agent can never re-delegate). Only non-delegable rows inside the
  actor's ceiling are revoked.
* Failure/concurrency: stale revision 40001, missing/foreign agent or Party P0002,
  ceiling/non-agent target/missing manager 42501, suspended or revoked agent 55000,
  invalid scope/provenance 22023.
* Roll-forward: nothing is backfilled. Downgrade restores the previous
  ``transition_agent_profile`` text and drops the two functions; it refuses while an
  active Representation granted to an AGENT exists.
* Falsification: tests/e2e/test_agent_configuration_representation_http.py (agent
  configures hours/exception/offering/price with the granted Representation; denied
  without it, after revoke and after agent revocation; agent cannot invoke the grant;
  ceiling; cross-tenant target; scope vocabulary; receipt replay).
"""

from alembic import op
from sqlalchemy import text

revision: str = "0014_agent_representations"
down_revision: str | None = "0013_holder_waitlist_authority"
branch_labels: str | None = None
depends_on: str | None = None

_AGENT_SCOPES = "'operations.manage_profile','operations.manage_supply','operations.manage_terms'"
_TRANSITION_SIGNATURE = "request_engine.transition_agent_profile(uuid, bigint, text, text)"
_TRANSITION_ANCHOR = "            v_new_revision := v_profile.revision + 1;\n"
_TRANSITION_ADDITION = """
            -- 0014: terminal revocation ends every Representation the agent holds.
            IF p_target_status = 'revoked' THEN
                UPDATE request_engine.representations
                   SET status = 'revoked',
                       revoked_at = clock_timestamp(),
                       revoked_by_principal_id = v_actor_id
                 WHERE organization_id = v_profile.organization_id
                   AND principal_id = v_profile.principal_id
                   AND status = 'active';
            END IF;
"""


def _replace_function_text(signature: str, old: str, new: str) -> None:
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    if definition.count(old) != 1:
        raise RuntimeError(f"Expected unique migration anchor in {signature}: {old!r}")
    # CREATE OR REPLACE keeps the installed owner and ACL.
    op.get_bind().exec_driver_sql(definition.replace(old, new, 1).replace("%", "%%"))


def upgrade() -> None:
    op.execute(f"""
CREATE FUNCTION request_cmd.lock_agent_representation_manager(p_agent_principal_id uuid)
    RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
        DECLARE
            v_actor_id uuid;
        BEGIN
            PERFORM request_engine.acquire_identity_topology_share();
            PERFORM request_engine.lock_tenant_staff_root();
            v_actor_id := request_engine.assert_staff_manager('agent.manage_authority');
            PERFORM 1
              FROM request_engine.agent_profiles
             WHERE organization_id = request_engine.current_organization_id()
               AND principal_id = p_agent_principal_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Agent profile not found' USING ERRCODE = 'P0002';
            END IF;
            RETURN v_actor_id;
        END
        $$;
ALTER FUNCTION request_cmd.lock_agent_representation_manager(uuid)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_cmd.lock_agent_representation_manager(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_cmd.lock_agent_representation_manager(uuid)
    TO request_engine_app;

CREATE FUNCTION request_engine.replace_agent_representations(
    p_agent_principal_id uuid,
    p_authority_party_id uuid,
    p_expected_authority_revision bigint,
    p_desired_scopes text[],
    p_provenance_reference text
) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
        DECLARE
            v_org_id uuid;
            v_actor_id uuid;
            v_profile_status text;
            v_target_kind text;
            v_current_revision bigint;
            v_scope text;
            v_desired text[];
        BEGIN
            PERFORM request_engine.acquire_identity_topology_share();
            PERFORM request_engine.lock_tenant_staff_root();
            v_actor_id := request_engine.assert_staff_manager('agent.manage_authority');
            v_org_id := request_engine.current_organization_id();
            v_desired := COALESCE(p_desired_scopes, ARRAY[]::text[]);

            IF p_provenance_reference IS NULL
               OR length(btrim(p_provenance_reference)) NOT BETWEEN 1 AND 500
               OR EXISTS (
                   SELECT 1 FROM unnest(v_desired) AS scope
                    WHERE scope IS NULL OR scope NOT IN ({_AGENT_SCOPES})
               )
               OR cardinality(v_desired)
                  <> cardinality(ARRAY(SELECT DISTINCT scope FROM unnest(v_desired) AS scope))
            THEN
                RAISE EXCEPTION 'Desired agent Representation scopes are invalid'
                    USING ERRCODE = '22023';
            END IF;

            SELECT status
              INTO v_profile_status
              FROM request_engine.agent_profiles
             WHERE organization_id = v_org_id
               AND principal_id = p_agent_principal_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Agent profile not found' USING ERRCODE = 'P0002';
            END IF;
            IF v_profile_status NOT IN ('pending', 'active') THEN
                RAISE EXCEPTION 'Suspended or revoked agents cannot receive Representations'
                    USING ERRCODE = '55000';
            END IF;
            IF p_agent_principal_id = v_actor_id THEN
                RAISE EXCEPTION 'Agent Representation self-delegation is forbidden'
                    USING ERRCODE = '42501';
            END IF;

            SELECT authority_revision, principal_kind
              INTO v_current_revision, v_target_kind
              FROM request_engine.principals
             WHERE organization_id = v_org_id
               AND id = p_agent_principal_id
               AND principal_plane = 'tenant'
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Agent profile not found' USING ERRCODE = 'P0002';
            END IF;
            IF v_target_kind <> 'agent' THEN
                RAISE EXCEPTION 'Agent Representation delegation requires an AGENT target'
                    USING ERRCODE = '42501';
            END IF;
            IF v_current_revision <> p_expected_authority_revision THEN
                RAISE EXCEPTION 'Agent authority revision is stale'
                    USING ERRCODE = '40001';
            END IF;

            PERFORM 1
              FROM request_engine.parties
             WHERE organization_id = v_org_id
               AND id = p_authority_party_id
               AND active
               AND party_kind = 'organization'
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Authority Party not found'
                    USING ERRCODE = 'P0002';
            END IF;

            -- The actor's delegable ceiling for this Party, locked once.
            PERFORM 1
              FROM request_engine.representations AS actor_rep
             WHERE actor_rep.organization_id = v_org_id
               AND actor_rep.principal_id = v_actor_id
               AND actor_rep.represented_party_id = p_authority_party_id
               AND actor_rep.status = 'active'
               AND actor_rep.delegable
             FOR SHARE;

            FOREACH v_scope IN ARRAY v_desired LOOP
                IF NOT EXISTS (
                    SELECT 1
                      FROM request_engine.representations AS actor_rep
                     WHERE actor_rep.organization_id = v_org_id
                       AND actor_rep.principal_id = v_actor_id
                       AND actor_rep.represented_party_id = p_authority_party_id
                       AND actor_rep.scope_key = v_scope
                       AND actor_rep.authority_kind = 'delegated'
                       AND actor_rep.status = 'active'
                       AND actor_rep.delegable
                       AND actor_rep.valid_from <= clock_timestamp()
                       AND (actor_rep.valid_until IS NULL
                            OR actor_rep.valid_until > clock_timestamp())
                ) THEN
                    RAISE EXCEPTION 'Desired Representation exceeds delegable ceiling'
                        USING ERRCODE = '42501';
                END IF;
            END LOOP;

            -- Revoke only delegated (non-delegable) agent rows inside the actor's ceiling.
            UPDATE request_engine.representations AS target_rep
               SET status = 'revoked',
                   revoked_at = clock_timestamp(),
                   revoked_by_principal_id = v_actor_id
             WHERE target_rep.organization_id = v_org_id
               AND target_rep.principal_id = p_agent_principal_id
               AND target_rep.represented_party_id = p_authority_party_id
               AND target_rep.status = 'active'
               AND NOT target_rep.delegable
               AND target_rep.scope_key IN ({_AGENT_SCOPES})
               AND NOT (target_rep.scope_key = ANY(v_desired))
               AND EXISTS (
                   SELECT 1
                     FROM request_engine.representations AS actor_rep
                    WHERE actor_rep.organization_id = v_org_id
                      AND actor_rep.principal_id = v_actor_id
                      AND actor_rep.represented_party_id = p_authority_party_id
                      AND actor_rep.scope_key = target_rep.scope_key
                      AND actor_rep.status = 'active'
                      AND actor_rep.delegable
               );

            FOREACH v_scope IN ARRAY v_desired LOOP
                IF NOT EXISTS (
                    SELECT 1
                      FROM request_engine.representations AS target_rep
                     WHERE target_rep.organization_id = v_org_id
                       AND target_rep.principal_id = p_agent_principal_id
                       AND target_rep.represented_party_id = p_authority_party_id
                       AND target_rep.scope_key = v_scope
                       AND target_rep.status = 'active'
                       AND target_rep.valid_from <= clock_timestamp()
                       AND (target_rep.valid_until IS NULL
                            OR target_rep.valid_until > clock_timestamp())
                ) THEN
                    INSERT INTO request_engine.representations (
                        organization_id, principal_id, represented_party_id,
                        authority_kind, scope_key, valid_until, delegable,
                        granted_by_principal_id, provenance_reference
                    ) VALUES (
                        v_org_id, p_agent_principal_id, p_authority_party_id,
                        'delegated', v_scope, NULL, false,
                        v_actor_id, btrim(p_provenance_reference)
                    );
                END IF;
            END LOOP;

            SELECT authority_revision INTO v_current_revision
              FROM request_engine.principals
             WHERE organization_id = v_org_id
               AND id = p_agent_principal_id;
            RETURN v_current_revision;
        END
        $$;
ALTER FUNCTION request_engine.replace_agent_representations(uuid, uuid, bigint, text[], text)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION
    request_engine.replace_agent_representations(uuid, uuid, bigint, text[], text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    request_engine.replace_agent_representations(uuid, uuid, bigint, text[], text)
    TO request_engine_app;
""")
    _replace_function_text(
        _TRANSITION_SIGNATURE, _TRANSITION_ANCHOR, _TRANSITION_ANCHOR + _TRANSITION_ADDITION
    )


def downgrade() -> None:
    op.execute("""
DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM request_engine.representations r
          JOIN request_engine.principals p
            ON p.organization_id = r.organization_id AND p.id = r.principal_id
         WHERE r.status = 'active' AND p.principal_kind = 'agent'
    ) THEN
        RAISE EXCEPTION 'active agent Representations exist; roll forward instead';
    END IF;
END $$;
""")
    _replace_function_text(
        _TRANSITION_SIGNATURE, _TRANSITION_ANCHOR + _TRANSITION_ADDITION, _TRANSITION_ANCHOR
    )
    op.execute("""
DROP FUNCTION request_engine.replace_agent_representations(uuid, uuid, bigint, text[], text);
DROP FUNCTION request_cmd.lock_agent_representation_manager(uuid);
""")
