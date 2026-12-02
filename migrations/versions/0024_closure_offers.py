"""Closed day / provider block: hold alternative times and offer them (T4).

Owner decision (2026-11-10, ``request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`` §4, §6 T4): when a day is
closed or a provider will not be there, each affected patient (nearest appointment
first) gets 2-3 alternative times the engine **holds** for them (the waitlist's
CapacityHold mechanism), paced; holds release after N hours; who does not answer in
2-4 h (1 h when the closure is tomorrow) goes to a staff call list. One offer per
closure and appointment, never twice; who triggered it and delivery are recorded.

Tables (Booking):

* ``closure_offer_runs``: one per closure (``closure_kind`` + ``closure_id``, the
  Location hours exception or the Resource schedule exception), who triggered it, the
  hold/answer windows and whether sending stopped (manual or a WhatsApp warning).
* ``closure_offer_items``: one per (run, Reservation) - the idempotency of «never notify
  the same appointment twice for the same closure» - with its paced ``send_at``, status
  (queued -> offered -> moved | declined | call_list -> resolved; skipped), the notice
  CommunicationTask, delivery facts and the staff resolution.
* ``closure_offer_slots``: the 1-3 held alternatives of an item, each tied to its
  ``capacity_holds`` row and the revalidated option it holds.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Booking (capacity holds, Reservations); Communications owns the notice.
* Guarantees: INV-CLOSURE-OFFER-001 (new), INV-CAPACITY-001 (holds are ordinary
  CapacityHolds with claims, so capacity triggers apply), INV-TENANT-001,
  INV-PROVENANCE-001.
* Change class: CONTROLLED additive; no existing row changes.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: start locks nothing but its own run row (unique
  closure key); a send step locks the item, the Reservation, then Resources (same order
  as reschedule) and inserts holds under savepoints; accept locks Reservation -> item ->
  hold -> Resources; expiry locks item -> holds -> Resources (no Reservation).
* Tenant/RLS/roles: RLS forced; runtime SELECT/INSERT/UPDATE (no DELETE: history).
* Roll-forward only.
* Falsification: tests/e2e/test_closure_offers_http.py.
"""

from alembic import op

revision: str = "0024_closure_offers"
down_revision: str | None = "0023_reservation_subject_change"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
CREATE TABLE request_engine.closure_offer_runs (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    closure_kind text NOT NULL,
    closure_id uuid NOT NULL,
    location_id uuid,
    resource_id uuid,
    closure_start_at timestamp with time zone NOT NULL,
    closure_end_at timestamp with time zone NOT NULL,
    patient_reason text,
    hold_hours integer NOT NULL,
    answer_minutes integer,
    status text DEFAULT 'active' NOT NULL,
    stop_reason text,
    stopped_at timestamp with time zone,
    triggered_by_principal_id uuid NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT closure_offer_runs_pkey PRIMARY KEY (id),
    CONSTRAINT closure_offer_runs_organization_id_id_key UNIQUE (organization_id, id),
    CONSTRAINT closure_offer_runs_closure_key UNIQUE (organization_id, closure_kind, closure_id),
    CONSTRAINT closure_offer_runs_kind_check CHECK (
        (closure_kind = 'location_closed' AND location_id IS NOT NULL AND resource_id IS NULL)
        OR (closure_kind = 'resource_unavailable' AND resource_id IS NOT NULL)
    ),
    CONSTRAINT closure_offer_runs_range_check CHECK (closure_end_at > closure_start_at),
    CONSTRAINT closure_offer_runs_hold_check CHECK (hold_hours BETWEEN 1 AND 72),
    CONSTRAINT closure_offer_runs_answer_check
        CHECK (answer_minutes IS NULL OR answer_minutes BETWEEN 30 AND 480),
    CONSTRAINT closure_offer_runs_status_check CHECK (
        (status = 'active' AND stop_reason IS NULL AND stopped_at IS NULL)
        OR (status = 'stopped' AND stop_reason IN ('manual', 'whatsapp_warning')
            AND stopped_at IS NOT NULL)
    ),
    CONSTRAINT closure_offer_runs_revision_check CHECK (revision > 0),
    CONSTRAINT closure_offer_runs_principal_fkey
        FOREIGN KEY (organization_id, triggered_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT closure_offer_runs_location_fkey
        FOREIGN KEY (organization_id, location_id)
        REFERENCES request_engine.locations (organization_id, id),
    CONSTRAINT closure_offer_runs_resource_fkey
        FOREIGN KEY (organization_id, resource_id)
        REFERENCES request_engine.resources (organization_id, id)
);

CREATE TABLE request_engine.closure_offer_items (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    run_id uuid NOT NULL,
    reservation_id uuid NOT NULL,
    subject_party_id uuid NOT NULL,
    original_start_at timestamp with time zone NOT NULL,
    ordinal integer NOT NULL,
    send_at timestamp with time zone NOT NULL,
    status text DEFAULT 'queued' NOT NULL,
    call_reason text,
    notice_task_id uuid,
    offered_at timestamp with time zone,
    answer_due_at timestamp with time zone,
    holds_expire_at timestamp with time zone,
    delivered_at timestamp with time zone,
    delivery_failed_at timestamp with time zone,
    answered_at timestamp with time zone,
    moved_to_start_at timestamp with time zone,
    resolution text,
    resolution_note text,
    resolved_by_principal_id uuid,
    resolved_at timestamp with time zone,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT closure_offer_items_pkey PRIMARY KEY (id),
    CONSTRAINT closure_offer_items_organization_id_id_key UNIQUE (organization_id, id),
    -- Never notify the same appointment twice for the same closure.
    CONSTRAINT closure_offer_items_once_key UNIQUE (organization_id, run_id, reservation_id),
    CONSTRAINT closure_offer_items_status_check CHECK (
        status IN ('queued', 'offered', 'moved', 'declined', 'call_list', 'resolved', 'skipped')
    ),
    CONSTRAINT closure_offer_items_call_reason_check CHECK (
        call_reason IS NULL
        OR call_reason IN ('no_answer', 'not_delivered', 'no_alternatives', 'sending_stopped')
    ),
    CONSTRAINT closure_offer_items_call_list_check
        CHECK (status <> 'call_list' OR call_reason IS NOT NULL),
    CONSTRAINT closure_offer_items_resolution_check CHECK (
        (status = 'resolved') = (resolved_at IS NOT NULL)
        AND (resolved_at IS NULL) = (resolution IS NULL)
        AND (resolution IS NULL
             OR resolution IN ('rescheduled', 'cancelled', 'unreachable', 'kept', 'other'))
        AND (resolution_note IS NULL
             OR (resolution_note = btrim(resolution_note)
                 AND char_length(resolution_note) BETWEEN 1 AND 250))
    ),
    CONSTRAINT closure_offer_items_moved_check
        CHECK ((status = 'moved') = (moved_to_start_at IS NOT NULL)),
    CONSTRAINT closure_offer_items_ordinal_check CHECK (ordinal > 0),
    CONSTRAINT closure_offer_items_revision_check CHECK (revision > 0),
    CONSTRAINT closure_offer_items_run_fkey
        FOREIGN KEY (organization_id, run_id)
        REFERENCES request_engine.closure_offer_runs (organization_id, id),
    CONSTRAINT closure_offer_items_reservation_fkey
        FOREIGN KEY (organization_id, reservation_id)
        REFERENCES request_engine.reservations (organization_id, id),
    CONSTRAINT closure_offer_items_subject_fkey
        FOREIGN KEY (organization_id, subject_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT closure_offer_items_resolver_fkey
        FOREIGN KEY (organization_id, resolved_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX closure_offer_items_reservation_idx
    ON request_engine.closure_offer_items USING btree (organization_id, reservation_id);
CREATE INDEX closure_offer_items_queue_idx
    ON request_engine.closure_offer_items USING btree (organization_id, send_at)
    WHERE status = 'queued';
CREATE INDEX closure_offer_items_task_idx
    ON request_engine.closure_offer_items USING btree (organization_id, notice_task_id)
    WHERE notice_task_id IS NOT NULL;

CREATE TABLE request_engine.closure_offer_slots (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    item_id uuid NOT NULL,
    ordinal integer NOT NULL,
    hold_id uuid NOT NULL,
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    option jsonb NOT NULL,
    status text DEFAULT 'held' NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT closure_offer_slots_pkey PRIMARY KEY (id),
    CONSTRAINT closure_offer_slots_ordinal_key UNIQUE (organization_id, item_id, ordinal),
    CONSTRAINT closure_offer_slots_hold_key UNIQUE (organization_id, hold_id),
    CONSTRAINT closure_offer_slots_ordinal_check CHECK (ordinal BETWEEN 1 AND 3),
    CONSTRAINT closure_offer_slots_range_check CHECK (end_at > start_at),
    CONSTRAINT closure_offer_slots_option_check CHECK (jsonb_typeof(option) = 'object'),
    CONSTRAINT closure_offer_slots_status_check
        CHECK (status IN ('held', 'taken', 'released', 'expired')),
    CONSTRAINT closure_offer_slots_item_fkey
        FOREIGN KEY (organization_id, item_id)
        REFERENCES request_engine.closure_offer_items (organization_id, id),
    CONSTRAINT closure_offer_slots_hold_fkey
        FOREIGN KEY (organization_id, hold_id)
        REFERENCES request_engine.capacity_holds (organization_id, id)
);
"""

_TABLES = ("closure_offer_runs", "closure_offer_items", "closure_offer_slots")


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
    raise RuntimeError("closure offers are history; roll forward")
