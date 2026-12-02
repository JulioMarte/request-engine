"""One scheduler of relative notification ladders: programs, occurrences, steps (N1).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.2): replace each domain's own reminder calendar by one Communications scheduler. The
domain that owns an anchor opens an occurrence in its own transaction; each step is a
row fired by a ScheduledAction ``communications/notification_step.fire`` v1, re-checks
the domain just before creating its CommunicationTask and records a skip reason when
it is no longer due; a domain stop cancels pending steps and their pending tasks
atomically. Receivables (payment reminders) is the first user.

Tables (tenant-scoped, RLS forced, app SELECT/INSERT/UPDATE):

* ``notification_programs``: a business's stored ladder for a program key (overrides
  the domain's default steps, or switches the program off). Optional; no row = the
  domain default (today's receivables policy mapping).
* ``notification_occurrences``: one per (subject, program, generation); ``active ->
  stopped | completed``. At most one active occurrence per subject and program
  (partial unique index).
* ``notification_steps``: the concrete steps (``planned -> created | skipped |
  cancelled``), each naming a catalog purpose (FK to ``notification_purposes``).
* ``communication_tasks.sender_hint``: N3 seam (nullable, unused by dispatch yet).

Legacy: ``receivable_notices`` rows planned before this migration keep their own
``receivables/payment_notice.send`` actions and finish as before (expand/migrate/contract:
no data is moved under FORCE RLS here); new plans use notification steps. A later
contract migration may drop the legacy table once no planned row remains.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications (scheduling); Receivables owns whether a step is due.
* Guarantees: INV-RECEIVABLE-001 (stop on paid/cancelled/re-plan/opt-out), new
  INV-NOTIFICATION-PROGRAM-001; INV-TENANT-001 (RLS) unchanged.
* Change class: CONTROLLED additive; one nullable column on communication_tasks.
* LOCK: the domain root (e.g. the receivable row ``FOR UPDATE``) before occurrence and
  step rows; the step fire takes the ScheduledAction fence, then the domain root (inside
  the due check), then the step row.
* Roll-forward only.
* Falsification: tests/e2e/test_receivables_http.py,
  tests/db/test_notification_program_scheduler.py.
"""

from alembic import op

revision: str = "0039_notification_programs"
down_revision: str | None = "0038_notification_purposes"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
CREATE TABLE request_engine.notification_programs (
    organization_id uuid NOT NULL,
    program_key text NOT NULL,
    enabled boolean NOT NULL,
    steps jsonb NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT notification_programs_pkey PRIMARY KEY (organization_id, program_key),
    CONSTRAINT notification_programs_key_check
        CHECK (program_key ~ '^[a-z][a-z0-9_.]{2,63}$'),
    CONSTRAINT notification_programs_steps_check CHECK (
        jsonb_typeof(steps) = 'array' AND jsonb_array_length(steps) <= 12
    ),
    CONSTRAINT notification_programs_revision_check CHECK (revision > 0),
    CONSTRAINT notification_programs_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id)
);

CREATE TABLE request_engine.notification_occurrences (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    program_key text NOT NULL,
    source_kind text NOT NULL,
    source_id uuid NOT NULL,
    generation text NOT NULL,
    anchor_at timestamp with time zone NOT NULL,
    timezone text NOT NULL,
    recipient_party_id uuid NOT NULL,
    task_source_kind text NOT NULL,
    task_dedupe_prefix text NOT NULL,
    render_context jsonb NOT NULL,
    program jsonb NOT NULL,
    status text DEFAULT 'active' NOT NULL,
    stop_reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT notification_occurrences_pkey PRIMARY KEY (id),
    CONSTRAINT notification_occurrences_org_id_key UNIQUE (organization_id, id),
    CONSTRAINT notification_occurrences_generation_key
        UNIQUE (organization_id, source_kind, source_id, program_key, generation),
    CONSTRAINT notification_occurrences_status_check
        CHECK (status IN ('active', 'stopped', 'completed')),
    CONSTRAINT notification_occurrences_stop_check
        CHECK ((status = 'stopped') = (stop_reason IS NOT NULL)),
    CONSTRAINT notification_occurrences_render_check
        CHECK (jsonb_typeof(render_context) = 'object' AND jsonb_typeof(program) = 'array'),
    CONSTRAINT notification_occurrences_text_check CHECK (
        length(source_kind) BETWEEN 1 AND 64 AND length(generation) BETWEEN 1 AND 128
        AND length(task_source_kind) BETWEEN 1 AND 64
        AND length(task_dedupe_prefix) BETWEEN 1 AND 64
    ),
    CONSTRAINT notification_occurrences_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id),
    CONSTRAINT notification_occurrences_recipient_fkey
        FOREIGN KEY (organization_id, recipient_party_id)
        REFERENCES request_engine.parties (organization_id, id)
);
CREATE UNIQUE INDEX notification_occurrences_one_active_uq
    ON request_engine.notification_occurrences
       (organization_id, source_kind, source_id, program_key)
    WHERE status = 'active';

CREATE TABLE request_engine.notification_steps (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    occurrence_id uuid NOT NULL,
    ordinal integer NOT NULL,
    purpose text NOT NULL,
    template_key text NOT NULL,
    due_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    optional boolean NOT NULL,
    dispatch_spread_seconds integer NOT NULL,
    sender_hint text,
    status text DEFAULT 'planned' NOT NULL,
    skip_reason text,
    communication_task_id uuid,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT notification_steps_pkey PRIMARY KEY (id),
    CONSTRAINT notification_steps_org_id_key UNIQUE (organization_id, id),
    CONSTRAINT notification_steps_ordinal_key UNIQUE (organization_id, occurrence_id, ordinal),
    CONSTRAINT notification_steps_ordinal_check CHECK (ordinal BETWEEN 1 AND 12),
    CONSTRAINT notification_steps_window_check CHECK (expires_at > due_at),
    CONSTRAINT notification_steps_spread_check
        CHECK (dispatch_spread_seconds BETWEEN 0 AND 3600),
    CONSTRAINT notification_steps_status_check
        CHECK (status IN ('planned', 'created', 'skipped', 'cancelled')),
    CONSTRAINT notification_steps_skip_check
        CHECK ((status = 'skipped') = (skip_reason IS NOT NULL)),
    CONSTRAINT notification_steps_task_check
        CHECK (status <> 'created' OR communication_task_id IS NOT NULL),
    CONSTRAINT notification_steps_occurrence_fkey
        FOREIGN KEY (organization_id, occurrence_id)
        REFERENCES request_engine.notification_occurrences (organization_id, id),
    CONSTRAINT notification_steps_purpose_fkey
        FOREIGN KEY (purpose) REFERENCES request_engine.notification_purposes (key),
    CONSTRAINT notification_steps_task_fkey
        FOREIGN KEY (organization_id, communication_task_id)
        REFERENCES request_engine.communication_tasks (organization_id, id)
);
CREATE INDEX notification_steps_occurrence_idx
    ON request_engine.notification_steps (organization_id, occurrence_id, status);

ALTER TABLE request_engine.communication_tasks ADD COLUMN sender_hint text;
ALTER TABLE request_engine.communication_tasks
    ADD CONSTRAINT communication_tasks_sender_hint_check
    CHECK (sender_hint IS NULL OR length(sender_hint) BETWEEN 1 AND 128);
"""

_TABLES = ("notification_programs", "notification_occurrences", "notification_steps")


def _security(table: str) -> str:
    return f"""
ALTER TABLE request_engine.{table} OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY {table}_tenant_policy ON request_engine.{table}
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.{table} FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.{table} TO request_engine_app;
GRANT ALL ON TABLE request_engine.{table} TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)
    for table in _TABLES:
        op.execute(_security(table))


def downgrade() -> None:
    raise RuntimeError("notification occurrences are delivery history; roll forward")
