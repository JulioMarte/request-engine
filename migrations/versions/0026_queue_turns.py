"""Queue turns: service day, readable ticket number, remote presence and queue policy.

Owner request (2026-11-11, design ``fila/DISENO.md`` Q0+Q1): the WhatsApp assistant gives
the client a turn number for today, how many are ahead and keeps them informed; a remote
turn waits at home and enters the room order when the client arrives. The audit found
that a QueueEntry has no service day (yesterday's ``waiting`` entries stay active forever,
inflate «ahead» and the one-active-entry index blocks that person today, B4), no readable
number (B10) and that ``queue.join`` marks an outside client as present (B3).

Changes (Queue owns every object; Booking owns the attendance primitive):

* ``queue_entries``: ``service_date`` (local day of the queue's location, else the
  organization default timezone, else UTC), ``ticket_number`` (1..n per queue and day,
  never reused), ``joined_presence`` (``remote`` | ``on_site``), ``joined_via``
  (``staff`` | ``agent`` | ``self``), ``arrival_lead_minutes``, ``passed_while_remote_at``
  and ``day_closed_at``. ``arrived_at`` becomes NULL while a remote turn has not arrived;
  presence is derived: ``arrived_at IS NULL`` means remote.
* ``queue_day_counters``: the per (queue, day) number serialization row. A BEFORE INSERT
  trigger fills ``service_date`` and takes ``last_number + 1`` with
  ``INSERT .. ON CONFLICT DO UPDATE`` (row lock), so concurrent admissions get distinct
  consecutive numbers and a rolled-back admission rolls its number back too.
* One active entry per subject, queue **and service day** (was: per subject and queue).
* ``guard_queue_entry_transition`` additionally allows ``waiting -> no_show`` (the
  end-of-day close of a remote turn that never arrived) and freezes ``service_date``,
  ``ticket_number``, ``joined_presence``, ``joined_via`` and a recorded ``arrived_at``.
* ``service_queues.resource_id``: optional professional of the queue («la fila de la
  Dra. X»), used by the estimator.
* ``service_queue_policies``: optional per-queue owner policy; no row means the owner
  defaults decided on 2026-11-10/11 (see ``queue/domain/turn_policy.py``).
* ``lock_inbound_contact_party_authority``: the holder path (the Party that possesses
  the sender's own number) also accepts ``queue.join`` and ``queue.manage`` (holder only;
  client-to-client Representations stay limited to appointment scopes).
* ``request_cmd.record_reservation_queue_arrival``: Booking's narrow primitive that marks
  a Reservation's attendance ``checked_in`` when its patient is physically admitted to a
  queue (B1). It also turns an automatic (``scheduled:no_show``) no-show back into
  ``checked_in``, bumps the Reservation revision, cancels pending Booking lifecycle
  actions (the no-show evaluation) and emits ``reservation.checked_in.v1``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (entries, counters, policies); Booking (attendance primitive).
* Guarantees: INV-QUEUE-FIFO (order unchanged: admitted_at, id), one active entry per
  subject (now per service day), INV-TENANT-001 (RLS forced on the new tables),
  attendance confirmation stays distinct from reservation confirmation.
* Change class: CONTROLLED additive plus one widened transition (waiting -> no_show) and
  one relaxed NOT NULL (``arrived_at``) replaced by an explicit presence CHECK.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: admissions keep locking the service queue row first;
  the counter row is locked inside the INSERT (queue -> counter); the attendance
  primitive locks reservation -> attendance after the queue (queue -> reservation, the
  same direction as before; Booking never locks a service queue).
* Backfill: ``service_date`` from ``admitted_at`` in the resolved timezone;
  ``ticket_number`` by (admitted_at, id) per queue and day; counters from the maximum.
* Roll-forward only.
* Falsification: tests/db/test_queue_turns.py and tests/e2e/test_queue_turns_http.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0026_queue_turns"
down_revision: str | None = "0025_tenant_controller_v14"
branch_labels: str | None = None
depends_on: str | None = None

_TIMEZONE_FUNCTION = """
CREATE FUNCTION request_engine.service_queue_timezone(p_organization_id uuid, p_queue_id uuid)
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
        'UTC'
    )
$$;
ALTER FUNCTION request_engine.service_queue_timezone(uuid, uuid)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.service_queue_timezone(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.service_queue_timezone(uuid, uuid)
    TO request_engine_app, request_engine_admin;
"""

_ENTRY_COLUMNS = """
-- The backfill below fires the deferred service-session coherence trigger; run it now so
-- the following ALTER TABLE does not meet pending trigger events.
SET CONSTRAINTS ALL IMMEDIATE;
ALTER TABLE request_engine.queue_entries
    ADD COLUMN service_date date,
    ADD COLUMN ticket_number integer,
    ADD COLUMN joined_presence text DEFAULT 'on_site' NOT NULL,
    ADD COLUMN joined_via text DEFAULT 'staff' NOT NULL,
    ADD COLUMN arrival_lead_minutes integer,
    ADD COLUMN passed_while_remote_at timestamp with time zone,
    ADD COLUMN day_closed_at timestamp with time zone,
    ADD COLUMN joined_contact_point_id uuid,
    ADD CONSTRAINT queue_entries_joined_contact_fkey
        FOREIGN KEY (organization_id, joined_contact_point_id)
        REFERENCES request_engine.party_contact_points (organization_id, id);

UPDATE request_engine.queue_entries e
   SET service_date = (e.admitted_at AT TIME ZONE
                       request_engine.service_queue_timezone(e.organization_id,
                                                             e.service_queue_id))::date
 WHERE e.service_date IS NULL;

WITH numbered AS (
    SELECT id,
           row_number() OVER (
               PARTITION BY organization_id, service_queue_id, service_date
               ORDER BY admitted_at, id
           ) AS n
      FROM request_engine.queue_entries
)
UPDATE request_engine.queue_entries e
   SET ticket_number = numbered.n
  FROM numbered
 WHERE numbered.id = e.id;

ALTER TABLE request_engine.queue_entries
    ALTER COLUMN service_date SET NOT NULL,
    ALTER COLUMN ticket_number SET NOT NULL,
    ALTER COLUMN arrived_at DROP NOT NULL,
    DROP CONSTRAINT queue_entries_arrival_order_ck,
    ADD CONSTRAINT queue_entries_ticket_number_ck CHECK (ticket_number > 0),
    ADD CONSTRAINT queue_entries_joined_presence_ck
        CHECK (joined_presence IN ('remote', 'on_site')),
    ADD CONSTRAINT queue_entries_joined_via_ck CHECK (joined_via IN ('staff', 'agent', 'self')),
    ADD CONSTRAINT queue_entries_arrival_lead_ck
        CHECK (arrival_lead_minutes IS NULL OR arrival_lead_minutes BETWEEN 0 AND 600),
    -- On-site admissions arrive before (or when) they are admitted, as before; a remote
    -- turn has no arrival until the client arrives, and then arrives after admission.
    ADD CONSTRAINT queue_entries_presence_ck CHECK (
        (joined_presence = 'on_site' AND arrived_at IS NOT NULL AND arrived_at <= admitted_at)
        OR (joined_presence = 'remote' AND (arrived_at IS NULL OR arrived_at >= admitted_at))
    ),
    ADD CONSTRAINT queue_entries_passed_remote_ck
        CHECK (passed_while_remote_at IS NULL OR joined_presence = 'remote');

DROP INDEX request_engine.queue_entries_one_active_subject_uq;
CREATE UNIQUE INDEX queue_entries_one_active_subject_day_uq
    ON request_engine.queue_entries USING btree
       (organization_id, service_queue_id, subject_party_id, service_date)
    WHERE status IN ('waiting', 'called', 'serving');
CREATE UNIQUE INDEX queue_entries_ticket_number_uq
    ON request_engine.queue_entries USING btree
       (organization_id, service_queue_id, service_date, ticket_number);
CREATE INDEX queue_entries_joined_contact_idx
    ON request_engine.queue_entries USING btree
       (organization_id, joined_contact_point_id, service_date)
    WHERE joined_contact_point_id IS NOT NULL;
CREATE INDEX queue_entries_day_order_idx
    ON request_engine.queue_entries USING btree
       (organization_id, service_queue_id, service_date, status, admitted_at, id);
"""

_COUNTERS = """
CREATE TABLE request_engine.queue_day_counters (
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    service_date date NOT NULL,
    last_number integer NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_day_counters_pkey
        PRIMARY KEY (organization_id, service_queue_id, service_date),
    CONSTRAINT queue_day_counters_last_number_check CHECK (last_number > 0),
    CONSTRAINT queue_day_counters_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id)
);
INSERT INTO request_engine.queue_day_counters
       (organization_id, service_queue_id, service_date, last_number)
SELECT organization_id, service_queue_id, service_date, max(ticket_number)
  FROM request_engine.queue_entries
 GROUP BY organization_id, service_queue_id, service_date;
"""

_POLICIES = """
ALTER TABLE request_engine.service_queues
    ADD COLUMN resource_id uuid,
    ADD CONSTRAINT service_queues_resource_fkey
        FOREIGN KEY (organization_id, resource_id)
        REFERENCES request_engine.resources (organization_id, id);

CREATE TABLE request_engine.service_queue_policies (
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    ordering text NOT NULL,
    remote_tickets boolean NOT NULL,
    remote_open_at time without time zone,
    on_site_reserved_percent integer NOT NULL,
    daily_cap integer,
    max_tickets_per_contact_per_day integer NOT NULL,
    missed_turn text NOT NULL,
    approaching_ahead_present integer NOT NULL,
    approaching_lead_minutes integer NOT NULL,
    max_auto_notices_per_ticket integer NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    updated_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT service_queue_policies_pkey PRIMARY KEY (organization_id, service_queue_id),
    CONSTRAINT service_queue_policies_ordering_check
        CHECK (ordering IN ('arrival', 'appointment_first')),
    CONSTRAINT service_queue_policies_reserved_check
        CHECK (on_site_reserved_percent BETWEEN 0 AND 100),
    CONSTRAINT service_queue_policies_cap_check CHECK (daily_cap IS NULL OR daily_cap > 0),
    CONSTRAINT service_queue_policies_contact_check
        CHECK (max_tickets_per_contact_per_day BETWEEN 1 AND 10),
    CONSTRAINT service_queue_policies_missed_check
        CHECK (missed_turn IN ('keep_place', 'lose_place')),
    CONSTRAINT service_queue_policies_ahead_check
        CHECK (approaching_ahead_present BETWEEN 1 AND 10),
    CONSTRAINT service_queue_policies_lead_check
        CHECK (approaching_lead_minutes BETWEEN 5 AND 240),
    CONSTRAINT service_queue_policies_notices_check
        CHECK (max_auto_notices_per_ticket BETWEEN 0 AND 10),
    CONSTRAINT service_queue_policies_revision_check CHECK (revision > 0),
    CONSTRAINT service_queue_policies_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id),
    CONSTRAINT service_queue_policies_principal_fkey
        FOREIGN KEY (organization_id, updated_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE TRIGGER service_queue_policies_revision_step
    BEFORE UPDATE ON request_engine.service_queue_policies
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_exact_revision_step();
CREATE TRIGGER service_queue_policies_touch
    BEFORE UPDATE ON request_engine.service_queue_policies
    FOR EACH ROW EXECUTE FUNCTION request_engine.touch_updated_at();
"""

_TRIGGERS = """
CREATE OR REPLACE FUNCTION request_engine.initialize_queue_entry_times()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    v_now timestamptz;
BEGIN
    IF NEW.joined_presence = 'remote' THEN
        -- A remote turn is admitted (it holds its place) but has not arrived.
        IF NEW.admitted_at IS NULL THEN
            NEW.admitted_at := clock_timestamp();
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.arrived_at IS NULL AND NEW.admitted_at IS NULL THEN
        v_now := clock_timestamp();
        NEW.arrived_at := v_now;
        NEW.admitted_at := v_now;
    ELSIF NEW.arrived_at IS NULL THEN
        NEW.arrived_at := NEW.admitted_at;
    ELSIF NEW.admitted_at IS NULL THEN
        NEW.admitted_at := NEW.arrived_at;
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION request_engine.assign_queue_ticket_number()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    IF NEW.service_date IS NULL THEN
        NEW.service_date := (
            COALESCE(NEW.admitted_at, clock_timestamp()) AT TIME ZONE
            request_engine.service_queue_timezone(NEW.organization_id, NEW.service_queue_id)
        )::date;
    END IF;
    IF NEW.ticket_number IS NOT NULL THEN
        RAISE EXCEPTION 'QueueEntry ticket_number is assigned by the service-day counter'
            USING ERRCODE = '23514';
    END IF;
    INSERT INTO request_engine.queue_day_counters AS c
           (organization_id, service_queue_id, service_date, last_number)
    VALUES (NEW.organization_id, NEW.service_queue_id, NEW.service_date, 1)
    ON CONFLICT (organization_id, service_queue_id, service_date)
    DO UPDATE SET last_number = c.last_number + 1, updated_at = clock_timestamp()
    RETURNING last_number INTO NEW.ticket_number;
    RETURN NEW;
END
$function$;
ALTER FUNCTION request_engine.assign_queue_ticket_number()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.assign_queue_ticket_number() FROM PUBLIC;
-- Runs after initialize_queue_entry_times ("queue_entries_initialize_times" < this name).
CREATE TRIGGER queue_entries_ticket_number
    BEFORE INSERT ON request_engine.queue_entries
    FOR EACH ROW EXECUTE FUNCTION request_engine.assign_queue_ticket_number();

CREATE OR REPLACE FUNCTION request_engine.guard_queue_entry_transition()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    IF NEW.service_date IS DISTINCT FROM OLD.service_date
       OR NEW.ticket_number IS DISTINCT FROM OLD.ticket_number
       OR NEW.joined_presence IS DISTINCT FROM OLD.joined_presence
       OR NEW.joined_via IS DISTINCT FROM OLD.joined_via
       OR NEW.joined_contact_point_id IS DISTINCT FROM OLD.joined_contact_point_id
       OR (OLD.arrived_at IS NOT NULL AND NEW.arrived_at IS DISTINCT FROM OLD.arrived_at) THEN
        RAISE EXCEPTION 'QueueEntry service day, number, admission and arrival are immutable'
            USING ERRCODE = '23514';
    END IF;

    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;

    IF NOT (
        (OLD.status = 'waiting' AND NEW.status IN ('called', 'cancelled', 'no_show')) OR
        (OLD.status = 'called' AND NEW.status IN ('serving', 'cancelled', 'no_show')) OR
        (OLD.status = 'serving' AND NEW.status = 'completed')
    ) THEN
        RAISE EXCEPTION 'invalid QueueEntry transition from % to %', OLD.status, NEW.status
            USING ERRCODE = '23514';
    END IF;

    IF OLD.status = 'waiting' AND NEW.status = 'no_show' AND NEW.day_closed_at IS NULL THEN
        RAISE EXCEPTION 'only the end-of-day close marks a waiting QueueEntry no-show'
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

_ATTENDANCE_PRIMITIVE = """
CREATE FUNCTION request_cmd.record_reservation_queue_arrival(
    p_organization_id uuid,
    p_reservation_id uuid
)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $function$
DECLARE
    v_status text;
    v_source text;
BEGIN
    IF request_engine.current_organization_id() IS DISTINCT FROM p_organization_id THEN
        RAISE EXCEPTION 'queue arrival attendance rejects foreign tenant authority'
            USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM request_engine.reservations r
     WHERE r.organization_id = p_organization_id AND r.id = p_reservation_id
       AND r.status = 'confirmed'
     FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    INSERT INTO request_engine.reservation_attendance (organization_id, reservation_id)
    VALUES (p_organization_id, p_reservation_id)
    ON CONFLICT (organization_id, reservation_id) DO NOTHING;
    SELECT a.status, a.source_key INTO v_status, v_source
      FROM request_engine.reservation_attendance a
     WHERE a.organization_id = p_organization_id AND a.reservation_id = p_reservation_id
     FOR UPDATE;
    IF v_status = 'checked_in'
       OR (v_status = 'no_show' AND v_source IS DISTINCT FROM 'scheduled:no_show') THEN
        RETURN false;
    END IF;
    UPDATE request_engine.reservation_attendance
       SET status = 'checked_in', checked_in_at = clock_timestamp(), no_show_at = NULL,
           source_key = 'queue:arrival', revision = revision + 1,
           updated_at = clock_timestamp()
     WHERE organization_id = p_organization_id AND reservation_id = p_reservation_id;
    UPDATE request_engine.reservations
       SET revision = revision + 1, updated_at = clock_timestamp()
     WHERE organization_id = p_organization_id AND id = p_reservation_id;
    UPDATE request_engine.scheduled_actions
       SET status = 'cancelled', updated_at = clock_timestamp()
     WHERE organization_id = p_organization_id
       AND owner_module = 'booking'
       AND subject_kind = 'Reservation'
       AND subject_id = p_reservation_id
       AND status = 'pending';
    INSERT INTO request_engine.outbox_messages
           (organization_id, event_type, schema_version, aggregate_kind, aggregate_id, payload)
    VALUES (p_organization_id, 'reservation.checked_in.v1', 1, 'Reservation', p_reservation_id,
            jsonb_build_object('reservation_id', p_reservation_id::text,
                               'source_key', 'queue:arrival'));
    RETURN true;
END
$function$;
ALTER FUNCTION request_cmd.record_reservation_queue_arrival(uuid, uuid)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_cmd.record_reservation_queue_arrival(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_cmd.record_reservation_queue_arrival(uuid, uuid)
    TO request_engine_app;
"""

_TABLES = ("queue_day_counters", "service_queue_policies")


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


def _holder_scopes_include_queue() -> None:
    """The holder of the sender's own number also takes/manages their own turn (E9)."""

    signature = "request_engine.lock_inbound_contact_party_authority(uuid,text,text,uuid,text)"
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    anchor = "'waitlist.join', 'waitlist.manage') THEN"
    if definition.count(anchor) != 1:
        raise RuntimeError(f"Expected unique migration anchor in {signature}")
    definition = definition.replace(
        anchor,
        "'waitlist.join', 'waitlist.manage', 'queue.join', 'queue.manage') THEN",
        1,
    )
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    op.execute(_TIMEZONE_FUNCTION)
    op.execute(_ENTRY_COLUMNS)
    op.execute(_COUNTERS)
    op.execute(_POLICIES)
    for table in _TABLES:
        op.execute(_security(table))
    op.execute(_TRIGGERS)
    op.execute(_ATTENDANCE_PRIMITIVE)
    _holder_scopes_include_queue()


def downgrade() -> None:
    raise RuntimeError("queue turns are history; roll forward")
