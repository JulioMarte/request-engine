"""Queue order facts (F7g): manual placement, closed priority kinds and visitor spacing.

Owner request (2026-11-11): a Dominican doctor's office sees patients by arrival plus
appointments, emergencies, legal priority (personas envejecientes - Ley 352-98,
embarazadas, personas con discapacidad - Ley 5-13) and medical sales reps («visitadores
médicos») between patients; the front desk moves a turn up/down or to a position, and a
patient may step out from WhatsApp and keep their place. F7e said «no mutable positions,
no generic priority values»; F7g keeps that spirit: closed kinds, append-only ordered
facts, audited, idempotent and revision-fenced. With no fact the order is unchanged.

* ``queue_entry_placements``: append-only «put this turn just before that one» (anchor
  NULL = at the end), with creator and an optional reason. Latest per entry wins.
* ``queue_entry_priorities``: append-only closed kind (``none``, ``urgent``,
  ``preferential``, ``visitor``) with creator and optional reason. Latest per entry wins.
* ``service_queue_policies.visitor_every_n_patients`` (default 3; 0 = visitors after
  every patient).
* ``organization_channel_policies.purpose`` accepts ``queue_hold_return`` («ya casi te
  toca; cuando vuelvas escríbeme»).
* ``lock_inbound_contact_party_authority``: the holder path (the Party that possesses the
  sender's own number) also accepts ``queue.recall_hold`` and
  ``queue.release_recall_hold`` («salgo un momento» / «ya volví»), holder only.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (facts, policy, holder scopes); Communications (purpose list).
* Guarantees: INV-TENANT-001 (FORCE RLS on both fact tables), INV-QUEUE-FIFO (no fact =>
  the F7e/Q1 order, unchanged), INV-QUEUE-ORDER-001 (facts are append-only: no UPDATE or
  DELETE privilege and an immutability trigger), INV-PATIENT-NOTICE-001 (closed purpose
  vocabulary, strict superset).
* Change class: CONTROLLED additive; one CHECK replaced by a strict superset; one column
  with a default; one function re-created from its installed text through a unique
  anchor (owner, ACL and SECURITY preserved by CREATE OR REPLACE).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: commands lock the service queue row, then the entry
  (the call_next order); the facts are inserted under those locks.
* Roll-forward only; nothing is backfilled (no fact = today's order).
* Falsification: tests/modules/queue/test_turn_ordering.py,
  tests/e2e/test_queue_order_facts_http.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0031_queue_order_facts"
down_revision: str | None = "0030_queue_arrival_guard"
branch_labels: str | None = None
depends_on: str | None = None

_PURPOSES = (
    "'appointment_confirmation'::text, 'appointment_reminder'::text, "
    "'attendance_confirmation_request'::text, 'slot_offer_available'::text, "
    "'operational_recovery_impact'::text, 'operational_recovery_rescheduled'::text, "
    "'third_party_consent'::text, 'reservation_changed'::text, "
    "'reservation_cancelled'::text, 'follow_up_due'::text, "
    "'queue_turn_approaching'::text, 'queue_turn_window_changed'::text, "
    "'queue_turn_next'::text, 'queue_called'::text, 'queue_doctor_delayed'::text, "
    "'queue_day_cancelled'::text, 'queue_hold_return'::text"
)

_FACTS = """
CREATE TABLE request_engine.queue_entry_placements (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    queue_entry_id uuid NOT NULL,
    before_queue_entry_id uuid,
    created_by_principal_id uuid NOT NULL,
    reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_entry_placements_pkey PRIMARY KEY (id),
    CONSTRAINT queue_entry_placements_not_self_check
        CHECK (before_queue_entry_id IS NULL OR before_queue_entry_id <> queue_entry_id),
    CONSTRAINT queue_entry_placements_reason_check
        CHECK (reason IS NULL OR (btrim(reason) <> '' AND length(reason) <= 250)),
    CONSTRAINT queue_entry_placements_entry_fkey
        FOREIGN KEY (organization_id, queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id),
    CONSTRAINT queue_entry_placements_anchor_fkey
        FOREIGN KEY (organization_id, before_queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id),
    CONSTRAINT queue_entry_placements_principal_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX queue_entry_placements_entry_idx
    ON request_engine.queue_entry_placements USING btree
       (organization_id, queue_entry_id, created_at DESC, id DESC);

CREATE TABLE request_engine.queue_entry_priorities (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    queue_entry_id uuid NOT NULL,
    priority text NOT NULL,
    created_by_principal_id uuid NOT NULL,
    reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_entry_priorities_pkey PRIMARY KEY (id),
    CONSTRAINT queue_entry_priorities_priority_check
        CHECK (priority IN ('none', 'urgent', 'preferential', 'visitor')),
    CONSTRAINT queue_entry_priorities_reason_check
        CHECK (reason IS NULL OR (btrim(reason) <> '' AND length(reason) <= 250)),
    CONSTRAINT queue_entry_priorities_entry_fkey
        FOREIGN KEY (organization_id, queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id),
    CONSTRAINT queue_entry_priorities_principal_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX queue_entry_priorities_entry_idx
    ON request_engine.queue_entry_priorities USING btree
       (organization_id, queue_entry_id, created_at DESC, id DESC);

CREATE FUNCTION request_engine.reject_queue_order_fact_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'QueueEntry order facts are immutable' USING ERRCODE = '23514';
END
$$;
ALTER FUNCTION request_engine.reject_queue_order_fact_mutation()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.reject_queue_order_fact_mutation() FROM PUBLIC;

CREATE TRIGGER queue_entry_placements_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_entry_placements
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_order_fact_mutation();
CREATE TRIGGER queue_entry_priorities_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_entry_priorities
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_order_fact_mutation();
"""


def _security(table: str) -> str:
    return f"""
ALTER TABLE request_engine.{table} OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY {table}_tenant_policy ON request_engine.{table}
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.{table} FROM PUBLIC;
GRANT SELECT, INSERT ON TABLE request_engine.{table} TO request_engine_app;
GRANT ALL ON TABLE request_engine.{table} TO request_engine_admin;
"""


_POLICY_AND_PURPOSE = f"""
ALTER TABLE request_engine.service_queue_policies
    ADD COLUMN visitor_every_n_patients integer DEFAULT 3 NOT NULL,
    ADD CONSTRAINT service_queue_policies_visitor_check
        CHECK (visitor_every_n_patients BETWEEN 0 AND 20);
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_check CHECK (
        purpose = ANY (ARRAY[{_PURPOSES}])
    );
"""


def _holder_scopes_include_step_out() -> None:
    signature = "request_engine.lock_inbound_contact_party_authority(uuid,text,text,uuid,text)"
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    anchor = "'queue.join', 'queue.manage') THEN"
    if definition.count(anchor) != 1:
        raise RuntimeError(f"Expected unique migration anchor in {signature}")
    definition = definition.replace(
        anchor,
        "'queue.join', 'queue.manage', 'queue.recall_hold', 'queue.release_recall_hold') THEN",
        1,
    )
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    op.execute(_FACTS)
    for table in ("queue_entry_placements", "queue_entry_priorities"):
        op.execute(_security(table))
    op.execute(_POLICY_AND_PURPOSE)
    _holder_scopes_include_step_out()


def downgrade() -> None:
    raise RuntimeError("queue order facts are history; roll forward")
