"""``service_queue_timezone`` falls back to the platform default clock, not UTC.

Round-3 audit 2026-12-01: when neither the queue's Location nor the organization names a
timezone, Queue judged the turn's day in UTC while Booking, Communications and the
waitlist offers use the platform default ``America/Santo_Domingo``
(``request_engine.platform.default_timezone.PLATFORM_DEFAULT_TIMEZONE``). The function is
re-created with the same signature, body and attributes except that last fallback;
``CREATE OR REPLACE`` keeps its owner and grants.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (service-day helper used by queue reads and the day close).
* Guarantees: INV-NO-SHOW-REBOOK-001 (same local day); queue day semantics unchanged for
  every organization with a timezone (all real ones).
* Change class: CONTROLLED; one STABLE SQL function body, same signature and privileges.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: none (pure read helper).
* Tenant/RLS/roles: unchanged (SECURITY INVOKER, same search_path, same grants).
* Backfill: none. ``queue_entries.service_date`` already written stays as written (only
  organizations without any timezone, none in production, would see a different day).
  Roll-forward only.
* Falsification: tests/db/test_platform_default_timezone.py.
"""

from alembic import op

revision: str = "0065_platform_default_tz"
down_revision: str | None = "0064_slot_opportunity_lead"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
CREATE OR REPLACE FUNCTION request_engine.service_queue_timezone(
    p_organization_id uuid, p_queue_id uuid
)
RETURNS text
LANGUAGE sql STABLE
SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
    SELECT COALESCE(
        (SELECT l.timezone
           FROM request_engine.service_queues q
           JOIN request_engine.locations l
             ON l.organization_id = q.organization_id AND l.id = q.location_id
          WHERE q.organization_id = p_organization_id AND q.id = p_queue_id),
        (SELECT o.default_timezone
           FROM request_engine.organizations o
          WHERE o.id = p_organization_id),
        'America/Santo_Domingo'
    )
$$;
"""


def upgrade() -> None:
    op.execute(_UPGRADE)


def downgrade() -> None:
    raise RuntimeError("roll forward")
