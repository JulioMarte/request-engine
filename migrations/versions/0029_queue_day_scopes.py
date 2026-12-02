"""Cross-tenant discovery of queues with live turns for the worker's queue-day stream.

Design ``fila`` Q0/Q2: a past service day must be closed even when nobody touches the
queue (B4), and turn notices that depend on time (the likely call approaching, a
professional who has not started) must be evaluated every minute, not only after a
call. The worker runs under its own role without tenant context, so - like
``request_cmd.find_recovery_sweep_scopes`` - discovery is a narrow SECURITY DEFINER
read that returns only (organization, queue) identities; every close or evaluation then
runs in an ordinary tenant transaction under RLS with the domain role.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue.
* Guarantees: INV-TENANT-001 (no tenant data crosses: identities only, then tenant
  transactions), least-privilege worker role (EXECUTE only).
* Change class: CONTROLLED additive (one function).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: read-only, no locks.
* Roll-forward only.
* Falsification: tests/e2e/test_queue_turn_notices_http.py (the stream closes a past day
  and creates the due notices).
"""

from alembic import op

revision: str = "0029_queue_day_scopes"
down_revision: str | None = "0028_queue_estimates_notices"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
CREATE FUNCTION request_cmd.find_queue_day_scopes(p_limit integer)
RETURNS TABLE(organization_id uuid, service_queue_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
    SELECT DISTINCT e.organization_id, e.service_queue_id
      FROM request_engine.queue_entries e
     WHERE e.status IN ('waiting', 'called')
     ORDER BY 1, 2
     LIMIT GREATEST(LEAST(COALESCE(p_limit, 0), 500), 0)
$$;
ALTER FUNCTION request_cmd.find_queue_day_scopes(integer) OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_cmd.find_queue_day_scopes(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_cmd.find_queue_day_scopes(integer)
    TO request_engine_worker, request_engine_admin;
"""
    )


def downgrade() -> None:
    raise RuntimeError("roll forward")
