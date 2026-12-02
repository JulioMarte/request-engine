"""Queue entry return to waiting (F7g): a called patient who is not there goes back.

Owner request (2026-11-11, live test as the secretary): once a turn is called the desk's
only exit was «No se presentó» (terminal), but a called patient is often in the bathroom
or outside. The desk puts the turn back to ``waiting`` without losing its place: keep
its derived place, next in line, or at the end.

* ``queue_entry_returns``: append-only fact of each return (entry, ``placement`` in
  ``keep_place`` | ``next`` | ``end``, the retracted ``called_at``, creator principal,
  optional reason). FORCE RLS, SELECT/INSERT only, immutability trigger.
* ``guard_queue_entry_transition`` additionally admits ``called -> waiting`` only when
  the call instant is cleared (``called_at`` NULL) and a return fact for exactly that
  retracted call exists (the fact is written first, in the same transaction). Every
  other rule is unchanged.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue.
* Guarantees: INV-TENANT-001 (FORCE RLS), INV-QUEUE-ORDER-001 (append-only desk facts;
  without one the order is unchanged), INV-QUEUE-ORDER-003 (a called entry returns to
  waiting only through the return command's fact).
* Change class: CONTROLLED additive; one trigger function re-created (same name, owner,
  trigger binding) with one more admitted transition.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: queue row lock, then entry lock (call_next order).
* Roll-forward only; nothing is backfilled.
* Falsification: tests/e2e/test_queue_order_facts_http.py, tests/db/test_queue_turn_guards.py.
"""

from alembic import op

revision: str = "0033_queue_entry_returns"
down_revision: str | None = "0032_tenant_controller_v16"
branch_labels: str | None = None
depends_on: str | None = None

_RETURNS = """
CREATE TABLE request_engine.queue_entry_returns (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    queue_entry_id uuid NOT NULL,
    placement text NOT NULL,
    called_at timestamp with time zone NOT NULL,
    created_by_principal_id uuid NOT NULL,
    reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_entry_returns_pkey PRIMARY KEY (id),
    CONSTRAINT queue_entry_returns_placement_check
        CHECK (placement IN ('keep_place', 'next', 'end')),
    CONSTRAINT queue_entry_returns_reason_check
        CHECK (reason IS NULL OR (btrim(reason) <> '' AND length(reason) <= 250)),
    CONSTRAINT queue_entry_returns_entry_fkey
        FOREIGN KEY (organization_id, queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id),
    CONSTRAINT queue_entry_returns_principal_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE UNIQUE INDEX queue_entry_returns_one_per_call_uq
    ON request_engine.queue_entry_returns USING btree
       (organization_id, queue_entry_id, called_at);
CREATE TRIGGER queue_entry_returns_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_entry_returns
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_order_fact_mutation();
ALTER TABLE request_engine.queue_entry_returns OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.queue_entry_returns ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.queue_entry_returns FORCE ROW LEVEL SECURITY;
CREATE POLICY queue_entry_returns_tenant_policy ON request_engine.queue_entry_returns
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.queue_entry_returns FROM PUBLIC;
GRANT SELECT, INSERT ON TABLE request_engine.queue_entry_returns TO request_engine_app;
GRANT ALL ON TABLE request_engine.queue_entry_returns TO request_engine_admin;
"""

_GUARD = """
CREATE OR REPLACE FUNCTION request_engine.guard_queue_entry_transition()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    IF NEW.service_date IS DISTINCT FROM OLD.service_date
       OR NEW.ticket_number IS DISTINCT FROM OLD.ticket_number
       OR NEW.joined_presence IS DISTINCT FROM OLD.joined_presence
       OR NEW.joined_via IS DISTINCT FROM OLD.joined_via
       OR NEW.joined_contact_point_id IS DISTINCT FROM OLD.joined_contact_point_id THEN
        RAISE EXCEPTION 'QueueEntry service day, number and admission are immutable'
            USING ERRCODE = '23514';
    END IF;
    IF OLD.arrived_at IS NOT NULL AND NEW.arrived_at IS NULL THEN
        RAISE EXCEPTION 'a recorded QueueEntry arrival cannot be erased'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF NOT (
        (OLD.status = 'waiting' AND NEW.status IN ('called', 'cancelled', 'no_show')) OR
        (OLD.status = 'called' AND NEW.status IN ('serving', 'cancelled', 'no_show', 'waiting')) OR
        (OLD.status = 'serving' AND NEW.status = 'completed')
    ) THEN
        RAISE EXCEPTION 'invalid QueueEntry transition from % to %', OLD.status, NEW.status
            USING ERRCODE = '23514';
    END IF;

    IF OLD.status = 'waiting' AND NEW.status = 'no_show' AND NEW.day_closed_at IS NULL THEN
        RAISE EXCEPTION 'only the end-of-day close marks a waiting QueueEntry no-show'
            USING ERRCODE = '23514';
    END IF;

    IF OLD.status = 'called' AND NEW.status = 'waiting' AND (
        NEW.called_at IS NOT NULL
        OR NOT EXISTS (
            SELECT 1 FROM request_engine.queue_entry_returns r
             WHERE r.organization_id = NEW.organization_id
               AND r.queue_entry_id = NEW.id
               AND r.called_at = OLD.called_at
        )
    ) THEN
        RAISE EXCEPTION 'a called QueueEntry returns to waiting only through a return fact'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.revision < OLD.revision THEN
        RAISE EXCEPTION 'QueueEntry revision cannot move backwards'
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END
$function$;
"""


def upgrade() -> None:
    op.execute(_RETURNS)
    op.execute(_GUARD)


def downgrade() -> None:
    raise RuntimeError("queue entry returns are history; roll forward")
