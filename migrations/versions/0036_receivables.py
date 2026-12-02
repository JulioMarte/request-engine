"""Receivables and payment reminders (E2, design cobros §5).

Owner request (2026-11-12, `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md`
§5): a business's billing system (an INTEGRATION principal) tells the engine what each
patient owes and when; the engine reminds the patient (3 days before, on the day, once
3 days late by default), honoring quiet hours and a per-patient opt-out, and stops the
moment the amount is paid or cancelled.

Tables (all tenant-scoped, RLS forced, app SELECT/INSERT/UPDATE):

* ``receivables``: one row per (organization, external_ref); ``party_id`` only when the
  customer resolved to an existing Party of the business (else ``resolution =
  'unresolved'`` and no reminder); ``revision`` bumps on every material change and is
  the plan revision of its notices.
* ``receivable_reminder_policies``: per-business policy and the authorized payment-link
  domains (absent row = defaults, no domain authorized).
* ``receivable_reminder_opt_outs``: a patient who asked for no payment reminders.
* ``receivable_notices``: the planned reminders of one plan revision
  (``planned -> created | skipped | cancelled``), each driving one ScheduledAction.

``organization_channel_policies`` accepts the three new purposes (strict superset CHECK).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Receivables (new module); Communications owns the tasks/purposes.
* Guarantees: new INV-RECEIVABLE-001; INV-TENANT-001 (RLS), INV-OUTBOX-001 unchanged.
* Change class: CONTROLLED additive. New tables, one CHECK superset; no backfill.
* LOCK: receivable row ``FOR UPDATE`` is the serialization root of ingestion, settle and
  notice preparation; notice rows are locked after it. Concurrent first ingestion of the
  same external_ref is decided by the unique key (``ON CONFLICT DO NOTHING`` + re-read).
* Roll-forward only.
* Falsification: tests/e2e/test_receivables_http.py.
"""

from alembic import op

revision: str = "0036_receivables"
down_revision: str | None = "0035_staff_delegation_via_agent"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS = (
    "'appointment_confirmation', 'appointment_reminder', 'attendance_confirmation_request', "
    "'slot_offer_available', 'operational_recovery_impact', 'operational_recovery_rescheduled', "
    "'third_party_consent', 'reservation_changed', 'reservation_cancelled', 'follow_up_due', "
    "'queue_turn_approaching', 'queue_turn_window_changed', 'queue_turn_next', 'queue_called', "
    "'queue_doctor_delayed', 'queue_day_cancelled', 'queue_hold_return'"
)
_ADDED = "'payment_due_soon', 'payment_due_today', 'payment_overdue'"

_SCHEMA = """
CREATE TABLE request_engine.receivables (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    external_ref text NOT NULL,
    source_principal_id uuid NOT NULL,
    party_id uuid,
    resolution text NOT NULL,
    customer_reference jsonb NOT NULL,
    amount numeric(12, 2) NOT NULL,
    currency text NOT NULL,
    concept text NOT NULL,
    due_date date NOT NULL,
    status text NOT NULL,
    status_source text NOT NULL,
    payment_url text,
    content_fingerprint text NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    settled_at timestamp with time zone,
    settled_by_principal_id uuid,
    CONSTRAINT receivables_pkey PRIMARY KEY (id),
    CONSTRAINT receivables_org_id_key UNIQUE (organization_id, id),
    CONSTRAINT receivables_external_ref_key UNIQUE (organization_id, external_ref),
    CONSTRAINT receivables_external_ref_check
        CHECK (external_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:\\-]{0,127}$'),
    CONSTRAINT receivables_resolution_check CHECK (
        (resolution = 'unresolved' AND party_id IS NULL)
        OR (resolution IN ('party_id', 'cedula', 'phone', 'email') AND party_id IS NOT NULL)
    ),
    CONSTRAINT receivables_customer_reference_check
        CHECK (jsonb_typeof(customer_reference) = 'object'),
    CONSTRAINT receivables_amount_check CHECK (amount > 0),
    CONSTRAINT receivables_currency_check CHECK (currency ~ '^[A-Z]{3}$'),
    CONSTRAINT receivables_concept_check
        CHECK (length(btrim(concept)) BETWEEN 1 AND 140),
    CONSTRAINT receivables_status_check CHECK (status IN ('pending', 'paid', 'cancelled')),
    CONSTRAINT receivables_status_source_check
        CHECK (status_source IN ('integration', 'staff')),
    CONSTRAINT receivables_settled_check CHECK (
        (status = 'pending' AND settled_at IS NULL)
        OR (status <> 'pending' AND settled_at IS NOT NULL)
    ),
    CONSTRAINT receivables_payment_url_check CHECK (
        payment_url IS NULL
        OR (payment_url LIKE 'https://%' AND length(payment_url) <= 2048)
    ),
    CONSTRAINT receivables_revision_check CHECK (revision > 0),
    CONSTRAINT receivables_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id),
    CONSTRAINT receivables_source_principal_fkey
        FOREIGN KEY (organization_id, source_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT receivables_settled_by_fkey
        FOREIGN KEY (organization_id, settled_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT receivables_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id)
);
CREATE INDEX receivables_party_pending_idx
    ON request_engine.receivables (organization_id, party_id, due_date)
    WHERE status = 'pending';
CREATE INDEX receivables_status_due_idx
    ON request_engine.receivables (organization_id, status, due_date, id);

CREATE TABLE request_engine.receivable_reminder_policies (
    organization_id uuid NOT NULL,
    enabled boolean NOT NULL,
    days_before integer NOT NULL,
    on_due_date boolean NOT NULL,
    overdue_every_days integer NOT NULL,
    overdue_max integer NOT NULL,
    send_local_time time without time zone NOT NULL,
    timezone text,
    allowed_payment_domains text[] NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    updated_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT receivable_reminder_policies_pkey PRIMARY KEY (organization_id),
    CONSTRAINT receivable_reminder_policies_days_before_check
        CHECK (days_before BETWEEN 0 AND 30),
    CONSTRAINT receivable_reminder_policies_overdue_check
        CHECK (overdue_every_days BETWEEN 1 AND 30 AND overdue_max BETWEEN 0 AND 10),
    CONSTRAINT receivable_reminder_policies_domains_check
        CHECK (cardinality(allowed_payment_domains) <= 20),
    CONSTRAINT receivable_reminder_policies_timezone_check
        CHECK (timezone IS NULL OR length(btrim(timezone)) BETWEEN 1 AND 64),
    CONSTRAINT receivable_reminder_policies_revision_check CHECK (revision > 0),
    CONSTRAINT receivable_reminder_policies_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id),
    CONSTRAINT receivable_reminder_policies_principal_fkey
        FOREIGN KEY (organization_id, updated_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);

CREATE TABLE request_engine.receivable_reminder_opt_outs (
    organization_id uuid NOT NULL,
    party_id uuid NOT NULL,
    opted_out boolean NOT NULL,
    recorded_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT receivable_reminder_opt_outs_pkey PRIMARY KEY (organization_id, party_id),
    CONSTRAINT receivable_reminder_opt_outs_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT receivable_reminder_opt_outs_principal_fkey
        FOREIGN KEY (organization_id, recorded_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);

CREATE TABLE request_engine.receivable_notices (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    receivable_id uuid NOT NULL,
    plan_revision bigint NOT NULL,
    purpose text NOT NULL,
    ordinal integer NOT NULL,
    due_at timestamp with time zone NOT NULL,
    status text DEFAULT 'planned' NOT NULL,
    skip_reason text,
    communication_task_id uuid,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT receivable_notices_pkey PRIMARY KEY (id),
    CONSTRAINT receivable_notices_org_id_key UNIQUE (organization_id, id),
    CONSTRAINT receivable_notices_plan_key
        UNIQUE (organization_id, receivable_id, plan_revision, purpose, ordinal),
    CONSTRAINT receivable_notices_purpose_check
        CHECK (purpose IN ('payment_due_soon', 'payment_due_today', 'payment_overdue')),
    CONSTRAINT receivable_notices_ordinal_check CHECK (ordinal BETWEEN 1 AND 10),
    CONSTRAINT receivable_notices_status_check
        CHECK (status IN ('planned', 'created', 'skipped', 'cancelled')),
    CONSTRAINT receivable_notices_skip_check CHECK (
        (status = 'skipped') = (skip_reason IS NOT NULL)
    ),
    CONSTRAINT receivable_notices_task_check CHECK (
        status <> 'created' OR communication_task_id IS NOT NULL
    ),
    CONSTRAINT receivable_notices_receivable_fkey
        FOREIGN KEY (organization_id, receivable_id)
        REFERENCES request_engine.receivables (organization_id, id)
);
CREATE INDEX receivable_notices_receivable_idx
    ON request_engine.receivable_notices (organization_id, receivable_id, status);
"""

_TABLES = (
    "receivables",
    "receivable_reminder_policies",
    "receivable_reminder_opt_outs",
    "receivable_notices",
)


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
    op.execute(
        f"""
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_check CHECK (
        purpose = ANY (ARRAY[{_PREVIOUS}, {_ADDED}])
    );
"""
    )
    op.execute(_SCHEMA)
    for table in _TABLES:
        op.execute(_security(table))


def downgrade() -> None:
    raise RuntimeError("receivables are business history; roll forward")
