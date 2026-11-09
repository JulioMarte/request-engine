"""Quiet hours for patient-facing notices (organization setting + recorded decision).

Business need (owner, 2026-11-08): the engine owns "when" a patient is written to.
Notices must not reach a patient at night: an organization has a quiet window
(default 21:00-07:00 local, configurable, can be switched off) and a dispatch that
would fall inside it is moved to the window end, except reminders/confirmations whose
appointment or expiry would pass first (those keep their original time). Which rule
applied is recorded on the task.

Change (expand-only):

* new ``request_engine.organization_quiet_hours`` (Communications): one row per
  organization; absence means the default window applies, enabled.
* ``request_engine.communication_tasks.quiet_hours_decision`` (nullable, closed
  vocabulary ``deferred_to_window_end`` / ``kept_for_deadline``): the last
  quiet-hours decision taken when the task was about to be sent.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications (transactional delivery timing).
* Guarantees: INV-TENANT-001 (unchanged pattern), the new INV-QUIET-HOURS-001.
* Change class: CONTROLLED additive. New table with standard tenant RLS, revision
  step and touch triggers; one nullable column with a CHECK. No backfill.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: configure locks the organization's row
  FOR UPDATE (or wins the unique insert), validates the optimistic revision, writes,
  audits; dispatch reads the row inside its existing task-locked transaction.
* Tenant/RLS/roles: ENABLE + FORCE RLS, tenant policy; ``request_engine_app``
  SELECT/INSERT/UPDATE, ``request_engine_admin`` ALL.
* Failure/concurrency: two first configurations race on the unique organization
  key; the loser gets a revision conflict, never an overwrite.
* Roll-forward: downgrade refuses while configured rows or recorded decisions exist.
* Falsification: tests/db/test_quiet_hours.py (configure/read and dispatch
  deferral on real PostgreSQL), tests/modules/communications/test_quiet_hours.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0016_patient_quiet_hours"
down_revision: str | None = "0015_patient_notice_purposes"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
CREATE TABLE request_engine.organization_quiet_hours (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    enabled boolean NOT NULL,
    local_start time without time zone NOT NULL,
    local_end time without time zone NOT NULL,
    timezone text,
    revision integer NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT organization_quiet_hours_pkey PRIMARY KEY (id),
    CONSTRAINT organization_quiet_hours_organization_id_key UNIQUE (organization_id),
    CONSTRAINT organization_quiet_hours_organization_id_fkey FOREIGN KEY (organization_id)
        REFERENCES request_engine.organizations (id),
    CONSTRAINT organization_quiet_hours_window_check CHECK (local_start <> local_end),
    CONSTRAINT organization_quiet_hours_timezone_check CHECK (
        timezone IS NULL OR (timezone <> '' AND char_length(timezone) <= 64)
    ),
    CONSTRAINT organization_quiet_hours_revision_check CHECK (revision >= 1)
);
ALTER TABLE request_engine.organization_quiet_hours OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.organization_quiet_hours ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.organization_quiet_hours FORCE ROW LEVEL SECURITY;
CREATE POLICY organization_quiet_hours_tenant_isolation
    ON request_engine.organization_quiet_hours
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE TRIGGER organization_quiet_hours_revision_step
    BEFORE UPDATE ON request_engine.organization_quiet_hours
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_exact_revision_step();
CREATE TRIGGER organization_quiet_hours_touch
    BEFORE UPDATE ON request_engine.organization_quiet_hours
    FOR EACH ROW EXECUTE FUNCTION request_engine.touch_updated_at();
REVOKE ALL ON TABLE request_engine.organization_quiet_hours FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.organization_quiet_hours
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.organization_quiet_hours TO request_engine_admin;

ALTER TABLE request_engine.communication_tasks
    ADD COLUMN quiet_hours_decision text,
    ADD CONSTRAINT communication_tasks_quiet_hours_decision_check CHECK (
        quiet_hours_decision IS NULL
        OR quiet_hours_decision = ANY (
            ARRAY['deferred_to_window_end'::text, 'kept_for_deadline'::text]
        )
    );
"""


def upgrade() -> None:
    op.execute(_UPGRADE)


def downgrade() -> None:
    bind = op.get_bind()
    configured = bind.execute(
        text("SELECT count(*) FROM request_engine.organization_quiet_hours")
    ).scalar_one()
    decided = bind.execute(
        text(
            "SELECT count(*) FROM request_engine.communication_tasks "
            "WHERE quiet_hours_decision IS NOT NULL"
        )
    ).scalar_one()
    if configured or decided:
        raise RuntimeError("quiet hours are configured or recorded; roll forward")
    op.execute(
        "ALTER TABLE request_engine.communication_tasks "
        "DROP CONSTRAINT communication_tasks_quiet_hours_decision_check, "
        "DROP COLUMN quiet_hours_decision"
    )
    op.execute("DROP TABLE request_engine.organization_quiet_hours")
