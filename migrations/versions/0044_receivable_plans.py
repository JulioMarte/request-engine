"""Recurring charge plans that generate one receivable per period (N6).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.3, phase N6): subscriptions, gym memberships and school fees are one model: a
recurring plan (RRULE subset) of amount / currency / concept per Party that generates one
receivable per period, each with its own payment-reminder occurrence (0039 scheduler).

* ``receivable_plans``: per business; ``external_ref`` (optional, unique: integration
  ingestion by reference), customer resolution like receivables (``party_id`` +
  ``resolution``), ``amount`` / ``currency`` / ``concept`` / ``payment_url``, canonical
  ``rrule`` and ``start_date``, ``status`` ``active | paused | cancelled | completed``,
  ``revision``, ``generated_through`` (last generated occurrence date).
* ``receivables.plan_id`` + ``plan_occurrence``: the plan period a receivable belongs to;
  unique per (plan, occurrence date): generation is idempotent.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Receivables (plans and their receivables); Communications only plans
  the reminders of each generated receivable through the existing contract.
* Guarantees: new INV-RECEIVABLE-PLAN-001; INV-RECEIVABLE-001 (each generated receivable
  is an ordinary receivable); INV-TENANT-001.
* Change class: CONTROLLED additive.
* LOCK: the plan row FOR UPDATE (commands and the generation action), then the
  receivables it writes; the unique (plan, occurrence) is the backstop.
* Roll-forward only.
* Falsification: tests/e2e/test_receivable_plans_http.py,
  tests/unit/test_receivable_recurrence.py.
"""

from alembic import op

revision: str = "0044_receivable_plans"
down_revision: str | None = "0043_notification_senders"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
CREATE TABLE request_engine.receivable_plans (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    external_ref text,
    source_principal_id uuid NOT NULL,
    party_id uuid,
    resolution text NOT NULL,
    customer_reference jsonb NOT NULL,
    amount numeric(12,2) NOT NULL,
    currency text NOT NULL,
    concept text NOT NULL,
    payment_url text,
    rrule text NOT NULL,
    start_date date NOT NULL,
    status text DEFAULT 'active' NOT NULL,
    generated_through date,
    content_fingerprint text NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT receivable_plans_pkey PRIMARY KEY (id),
    CONSTRAINT receivable_plans_org_id_key UNIQUE (organization_id, id),
    CONSTRAINT receivable_plans_external_ref_key UNIQUE (organization_id, external_ref),
    CONSTRAINT receivable_plans_external_ref_check CHECK (
        external_ref IS NULL OR external_ref ~ '^[A-Za-z0-9][A-Za-z0-9._:\\-]{0,100}$'
    ),
    CONSTRAINT receivable_plans_resolution_check CHECK (
        (resolution = 'unresolved' AND party_id IS NULL)
        OR (resolution IN ('party_id', 'cedula', 'phone', 'email') AND party_id IS NOT NULL)
    ),
    CONSTRAINT receivable_plans_customer_check
        CHECK (jsonb_typeof(customer_reference) = 'object'),
    CONSTRAINT receivable_plans_amount_check CHECK (amount > 0),
    CONSTRAINT receivable_plans_currency_check CHECK (currency ~ '^[A-Z]{3}$'),
    CONSTRAINT receivable_plans_concept_check
        CHECK (length(btrim(concept)) BETWEEN 1 AND 140),
    CONSTRAINT receivable_plans_payment_url_check CHECK (
        payment_url IS NULL OR (payment_url LIKE 'https://%' AND length(payment_url) <= 2048)
    ),
    CONSTRAINT receivable_plans_rrule_check CHECK (length(rrule) BETWEEN 1 AND 200),
    CONSTRAINT receivable_plans_status_check
        CHECK (status IN ('active', 'paused', 'cancelled', 'completed')),
    CONSTRAINT receivable_plans_generated_check
        CHECK (generated_through IS NULL OR generated_through >= start_date),
    CONSTRAINT receivable_plans_revision_check CHECK (revision > 0),
    CONSTRAINT receivable_plans_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id),
    CONSTRAINT receivable_plans_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT receivable_plans_source_principal_fkey
        FOREIGN KEY (organization_id, source_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX receivable_plans_party_idx
    ON request_engine.receivable_plans (organization_id, party_id, status);

ALTER TABLE request_engine.receivable_plans OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.receivable_plans ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.receivable_plans FORCE ROW LEVEL SECURITY;
CREATE POLICY receivable_plans_tenant_policy ON request_engine.receivable_plans
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.receivable_plans FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.receivable_plans TO request_engine_app;
GRANT ALL ON TABLE request_engine.receivable_plans TO request_engine_admin;

ALTER TABLE request_engine.receivables
    ADD COLUMN plan_id uuid,
    ADD COLUMN plan_occurrence date,
    ADD CONSTRAINT receivables_plan_check
        CHECK ((plan_id IS NULL) = (plan_occurrence IS NULL)),
    ADD CONSTRAINT receivables_plan_fkey FOREIGN KEY (organization_id, plan_id)
        REFERENCES request_engine.receivable_plans (organization_id, id);
CREATE UNIQUE INDEX receivables_plan_occurrence_uq
    ON request_engine.receivables (organization_id, plan_id, plan_occurrence)
    WHERE plan_id IS NOT NULL;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)


def downgrade() -> None:
    raise RuntimeError("billing plans and their receivables are history; roll forward")
