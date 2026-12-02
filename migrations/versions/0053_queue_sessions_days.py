"""The complete arrival-order queue: sessions (tandas), turns for later days, turns for
another person, the day-before notice, delays, released turns and refusal facts (ADR 0030).

Owner decision (2026-11-14, ``request-engine-app/docs/planes/fila-avisos-y-seguimiento.md``
§4.0 and §9, F2-F8, F10): «En RD trabajamos principalmente por orden de llegada; el
sistema debe permitirles seguir trabajando como lo han hecho y organizar todo poco a poco,
de manera automática.» Until now a turn existed only for today and only for the holder.

Changes (Queue owns every object; Communications owns the purpose catalog rows):

* ``queue_sessions``: a queue's sessions («Mañana», «Tarde»): ISO weekdays, local start,
  optional end, optional per-session cap and remote opening. Configuration with a
  revision; removal deactivates (history keeps its references).
* ``queue_entries.queue_session_id``: the session of a turn (NULL = the whole day, the
  behavior of a queue without sessions). Same-queue composite foreign key; immutable.
* ``queue_session_day_counters`` and ``assign_queue_ticket_number``: the number restarts
  per (queue, day, session), like the secretary's notebook per session. A queue without
  sessions keeps ``queue_day_counters``. The unique number index becomes
  (queue, day, session, number) with NULLS NOT DISTINCT.
* ``service_queue_policies.advance_days`` (0 = today only, as before) and
  ``day_before_notice_at`` (local time of the day-before notice; NULL = off);
  ``service_queues.default_advance_days``: what a queue without a stored policy uses:
  0 for every existing queue (no behavior change), 7 for queues created from now on.
* ``queue_session_delays``: append-only «the session of that day starts at …» facts
  (latest wins), read by the estimator and the notices.
* ``queue_entry_releases``: why a turn was released by a closed day (location closure or
  provider block); one per entry, immutable; the notice reader tells it.
* ``queue_turn_refusals``: remote admissions refused by a cap or by the day (counts for
  the owner metrics; no contact data); one per (principal, idempotency key).
* ``lock_inbound_contact_party_authority``: a client-to-client Representation for
  ``appointments.book`` also authorizes ``queue.join`` and one for
  ``appointments.manage`` authorizes ``queue.manage`` («same rule as appointments»; the
  turn is the arrival-mode form of an appointment). No new Representation scope.
* ``notification_purposes``: ``queue_turn_day_before`` (replyable, reply kind
  ``queue_turn``), ``queue_session_delayed`` and ``queue_turn_released``; the reply-kind
  CHECK accepts ``queue_turn``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (sessions, entries, counters, policy, delays, releases,
  refusals); Tenancy's authority function is extended for Queue scopes only;
  Communications (purpose rows).
* Guarantees: INV-QUEUE-TURN-001 (number per queue, day and now session; never reused;
  consecutive under concurrency), INV-QUEUE-SESSION-001, INV-QUEUE-FUTURE-001,
  INV-QUEUE-REPRESENTATION-001, INV-QUEUE-RELEASE-001, INV-TENANT-001 (RLS forced on
  every new table), INV-AUTHORITY-001 (representation stays exact, current, unchained).
* Change class: CONTROLLED additive. One unique index replaced by a stricter-keyed one
  over the same rows (existing rows have NULL session: identical uniqueness); one
  trigger function and one guard function replaced (same signatures).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: admissions keep the service-queue row as first
  lock; the session counter row is locked inside the INSERT (queue -> counter), exactly
  like the day counter. Session configuration locks the queue row first too.
* Backfill: none (existing entries have no session; existing policies get
  ``advance_days = 0`` and the default notice time, which only matters for future-day
  turns that cannot exist yet).
* Roll-forward only.
* Falsification: tests/e2e/test_queue_sessions_days_http.py,
  tests/integration/v3_first_vertical/test_queue_session_cap_race.py,
  tests/db/test_queue_turn_guards.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0053_queue_sessions_days"
down_revision: str | None = "0052_native_login_email"
branch_labels: str | None = None
depends_on: str | None = None

_SESSIONS = """
CREATE TABLE request_engine.queue_sessions (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    display_name text NOT NULL,
    iso_weekdays smallint[] NOT NULL,
    starts_at time without time zone NOT NULL,
    ends_at time without time zone,
    turn_cap integer,
    remote_opens_at time without time zone,
    active boolean DEFAULT true NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_by_principal_id uuid NOT NULL,
    updated_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_sessions_pkey PRIMARY KEY (id),
    CONSTRAINT queue_sessions_queue_id_key UNIQUE (organization_id, service_queue_id, id),
    CONSTRAINT queue_sessions_name_check
        CHECK (btrim(display_name) = display_name AND length(display_name) BETWEEN 1 AND 60),
    CONSTRAINT queue_sessions_weekdays_check CHECK (
        cardinality(iso_weekdays) BETWEEN 1 AND 7
        AND iso_weekdays <@ ARRAY[1, 2, 3, 4, 5, 6, 7]::smallint[]
    ),
    CONSTRAINT queue_sessions_window_check CHECK (ends_at IS NULL OR ends_at > starts_at),
    CONSTRAINT queue_sessions_remote_open_check
        CHECK (remote_opens_at IS NULL OR ends_at IS NULL OR remote_opens_at < ends_at),
    CONSTRAINT queue_sessions_cap_check CHECK (turn_cap IS NULL OR turn_cap BETWEEN 1 AND 1000),
    CONSTRAINT queue_sessions_revision_check CHECK (revision > 0),
    CONSTRAINT queue_sessions_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id),
    CONSTRAINT queue_sessions_created_by_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT queue_sessions_updated_by_fkey
        FOREIGN KEY (organization_id, updated_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE UNIQUE INDEX queue_sessions_active_name_uq
    ON request_engine.queue_sessions USING btree
       (organization_id, service_queue_id, lower(display_name)) WHERE active;
CREATE TRIGGER queue_sessions_revision_step
    BEFORE UPDATE ON request_engine.queue_sessions
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_exact_revision_step();
CREATE TRIGGER queue_sessions_touch
    BEFORE UPDATE ON request_engine.queue_sessions
    FOR EACH ROW EXECUTE FUNCTION request_engine.touch_updated_at();

ALTER TABLE request_engine.queue_entries
    ADD COLUMN queue_session_id uuid,
    ADD CONSTRAINT queue_entries_session_fkey
        FOREIGN KEY (organization_id, service_queue_id, queue_session_id)
        REFERENCES request_engine.queue_sessions (organization_id, service_queue_id, id);
CREATE INDEX queue_entries_session_day_idx
    ON request_engine.queue_entries USING btree
       (organization_id, service_queue_id, service_date, queue_session_id, status)
    WHERE queue_session_id IS NOT NULL;

DROP INDEX request_engine.queue_entries_ticket_number_uq;
CREATE UNIQUE INDEX queue_entries_ticket_number_uq
    ON request_engine.queue_entries USING btree
       (organization_id, service_queue_id, service_date, queue_session_id, ticket_number)
    NULLS NOT DISTINCT;

CREATE TABLE request_engine.queue_session_day_counters (
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    service_date date NOT NULL,
    queue_session_id uuid NOT NULL,
    last_number integer NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_session_day_counters_pkey
        PRIMARY KEY (organization_id, service_queue_id, service_date, queue_session_id),
    CONSTRAINT queue_session_day_counters_last_number_check CHECK (last_number > 0),
    CONSTRAINT queue_session_day_counters_session_fkey
        FOREIGN KEY (organization_id, service_queue_id, queue_session_id)
        REFERENCES request_engine.queue_sessions (organization_id, service_queue_id, id)
);
"""

_POLICY = """
ALTER TABLE request_engine.service_queue_policies
    ADD COLUMN advance_days smallint DEFAULT 0 NOT NULL,
    ADD COLUMN day_before_notice_at time without time zone DEFAULT '16:00',
    ADD CONSTRAINT service_queue_policies_advance_check CHECK (advance_days BETWEEN 0 AND 60);
ALTER TABLE request_engine.service_queues
    ADD COLUMN default_advance_days smallint DEFAULT 0 NOT NULL,
    ADD CONSTRAINT service_queues_default_advance_check
        CHECK (default_advance_days BETWEEN 0 AND 60);
-- Existing queues keep 0 (today only); queues created from now on start at 7 days.
ALTER TABLE request_engine.service_queues ALTER COLUMN default_advance_days SET DEFAULT 7;
"""

_FACTS = """
CREATE FUNCTION request_engine.reject_queue_fact_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'queue facts are immutable' USING ERRCODE = '23514';
END
$$;
ALTER FUNCTION request_engine.reject_queue_fact_mutation()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.reject_queue_fact_mutation() FROM PUBLIC;

CREATE TABLE request_engine.queue_session_delays (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    queue_session_id uuid,
    service_date date NOT NULL,
    planned_start_at timestamp with time zone,
    starts_at timestamp with time zone NOT NULL,
    reason text,
    created_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_session_delays_pkey PRIMARY KEY (id),
    CONSTRAINT queue_session_delays_reason_check
        CHECK (reason IS NULL OR (btrim(reason) = reason AND length(reason) BETWEEN 1 AND 120)),
    CONSTRAINT queue_session_delays_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id),
    CONSTRAINT queue_session_delays_session_fkey
        FOREIGN KEY (organization_id, service_queue_id, queue_session_id)
        REFERENCES request_engine.queue_sessions (organization_id, service_queue_id, id),
    CONSTRAINT queue_session_delays_principal_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX queue_session_delays_day_idx
    ON request_engine.queue_session_delays USING btree
       (organization_id, service_queue_id, service_date, created_at DESC, id DESC);
CREATE TRIGGER queue_session_delays_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_session_delays
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_fact_mutation();

CREATE TABLE request_engine.queue_entry_releases (
    organization_id uuid NOT NULL,
    queue_entry_id uuid NOT NULL,
    release_kind text NOT NULL,
    closure_id uuid NOT NULL,
    closure_start_at timestamp with time zone NOT NULL,
    closure_end_at timestamp with time zone NOT NULL,
    patient_reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_entry_releases_pkey PRIMARY KEY (organization_id, queue_entry_id),
    CONSTRAINT queue_entry_releases_kind_check
        CHECK (release_kind IN ('location_closed', 'resource_unavailable')),
    CONSTRAINT queue_entry_releases_window_check CHECK (closure_end_at > closure_start_at),
    CONSTRAINT queue_entry_releases_reason_check
        CHECK (patient_reason IS NULL OR patient_reason ~ '^[a-z][a-z0-9_]{1,63}$'),
    CONSTRAINT queue_entry_releases_entry_fkey
        FOREIGN KEY (organization_id, queue_entry_id)
        REFERENCES request_engine.queue_entries (organization_id, id)
);
CREATE INDEX queue_entry_releases_recent_idx
    ON request_engine.queue_entry_releases USING btree (organization_id, created_at DESC);
CREATE TRIGGER queue_entry_releases_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_entry_releases
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_fact_mutation();

CREATE TABLE request_engine.queue_turn_refusals (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    service_queue_id uuid NOT NULL,
    queue_session_id uuid,
    requested_date date NOT NULL,
    reason text NOT NULL,
    joined_via text NOT NULL,
    principal_id uuid NOT NULL,
    idempotency_key text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT queue_turn_refusals_pkey PRIMARY KEY (id),
    CONSTRAINT queue_turn_refusals_attempt_key
        UNIQUE (organization_id, principal_id, idempotency_key),
    CONSTRAINT queue_turn_refusals_reason_check CHECK (reason ~ '^[a-z][a-z0-9_]{2,63}$'),
    CONSTRAINT queue_turn_refusals_via_check CHECK (joined_via IN ('staff', 'agent', 'self')),
    CONSTRAINT queue_turn_refusals_key_check CHECK (length(idempotency_key) BETWEEN 1 AND 250),
    CONSTRAINT queue_turn_refusals_queue_fkey
        FOREIGN KEY (organization_id, service_queue_id)
        REFERENCES request_engine.service_queues (organization_id, id),
    CONSTRAINT queue_turn_refusals_session_fkey
        FOREIGN KEY (organization_id, service_queue_id, queue_session_id)
        REFERENCES request_engine.queue_sessions (organization_id, service_queue_id, id),
    CONSTRAINT queue_turn_refusals_principal_fkey
        FOREIGN KEY (organization_id, principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
CREATE INDEX queue_turn_refusals_queue_idx
    ON request_engine.queue_turn_refusals USING btree
       (organization_id, service_queue_id, requested_date);
CREATE TRIGGER queue_turn_refusals_immutable
    BEFORE DELETE OR UPDATE ON request_engine.queue_turn_refusals
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_queue_fact_mutation();
"""

_TRIGGERS = """
CREATE OR REPLACE FUNCTION request_engine.assign_queue_ticket_number()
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
    IF NEW.queue_session_id IS NULL THEN
        INSERT INTO request_engine.queue_day_counters AS c
               (organization_id, service_queue_id, service_date, last_number)
        VALUES (NEW.organization_id, NEW.service_queue_id, NEW.service_date, 1)
        ON CONFLICT (organization_id, service_queue_id, service_date)
        DO UPDATE SET last_number = c.last_number + 1, updated_at = clock_timestamp()
        RETURNING last_number INTO NEW.ticket_number;
    ELSE
        -- The number restarts per session (the secretary's notebook per session).
        INSERT INTO request_engine.queue_session_day_counters AS c
               (organization_id, service_queue_id, service_date, queue_session_id,
                last_number)
        VALUES (NEW.organization_id, NEW.service_queue_id, NEW.service_date,
                NEW.queue_session_id, 1)
        ON CONFLICT (organization_id, service_queue_id, service_date, queue_session_id)
        DO UPDATE SET last_number = c.last_number + 1, updated_at = clock_timestamp()
        RETURNING last_number INTO NEW.ticket_number;
    END IF;
    RETURN NEW;
END
$function$;
"""

_GUARD_ANCHOR = "OR NEW.joined_contact_point_id IS DISTINCT FROM OLD.joined_contact_point_id THEN"
_GUARD_REPLACEMENT = (
    "OR NEW.joined_contact_point_id IS DISTINCT FROM OLD.joined_contact_point_id\n"
    "       OR NEW.queue_session_id IS DISTINCT FROM OLD.queue_session_id THEN"
)

_AUTHORITY = """
CREATE OR REPLACE FUNCTION request_engine.lock_inbound_contact_party_authority(
    p_organization_id uuid,
    p_channel text,
    p_normalized_value text,
    p_subject_party_id uuid,
    p_scope_key text
) RETURNS TABLE(
    contact_point_id uuid,
    acting_party_id uuid,
    party_representation_id uuid,
    authority_kind text
)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- S4/E8: a channel-attested inbound contact is authority only through a current
-- possession of a contact point that belongs to its own active Party (staff possession,
-- or channel possession attested within 180 days). Holder: that Party is the subject,
-- for appointment scopes, requests.submit, waitlist.join/manage and the queue scopes.
-- Representative: that Party holds an active, currently valid, exact-scope
-- client-to-client Representation of the active subject (appointment scopes only, by
-- table CHECK). ADR 0030: a queue turn is the arrival-mode form of an appointment, so
-- queue.join is authorized by an appointments.book Representation and queue.manage by an
-- appointments.manage one. Never a chain.
DECLARE
    v_representation_scope text := CASE p_scope_key
        WHEN 'queue.join' THEN 'appointments.book'
        WHEN 'queue.manage' THEN 'appointments.manage'
        ELSE p_scope_key
    END;
BEGIN
    IF p_scope_key NOT IN ('appointments.book', 'appointments.manage', 'requests.submit',
                           'waitlist.join', 'waitlist.manage', 'queue.join', 'queue.manage',
                           'queue.recall_hold', 'queue.release_recall_hold') THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, NULL::uuid, 'self'::text
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties holder
            ON holder.organization_id = cp.organization_id
           AND holder.id = cp.party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND cp.party_id = p_subject_party_id
           AND holder.active
         FOR SHARE OF cp, holder;
    IF FOUND OR v_representation_scope NOT IN ('appointments.book', 'appointments.manage') THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, pr.id, pr.authority_kind
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties representative
            ON representative.organization_id = cp.organization_id
           AND representative.id = cp.party_id
          JOIN request_engine.party_representations pr
            ON pr.organization_id = cp.organization_id
           AND pr.representative_party_id = cp.party_id
          JOIN request_engine.parties subject
            ON subject.organization_id = pr.organization_id
           AND subject.id = pr.represented_party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND representative.active
           AND pr.represented_party_id = p_subject_party_id
           AND pr.scope_key = v_representation_scope
           AND pr.status = 'active'
           AND pr.valid_from <= clock_timestamp()
           AND pr.valid_until > clock_timestamp()
           AND subject.active
         FOR SHARE OF cp, representative, pr, subject;
END
$$;
"""

_W = "ARRAY['whatsapp']"
_ALL = "ARRAY['whatsapp','sms','email','phone','voice']"

_PURPOSES = f"""
ALTER TABLE request_engine.notification_purposes
    DROP CONSTRAINT notification_purposes_reply_check,
    ADD CONSTRAINT notification_purposes_reply_check CHECK (
        (replyable AND reply_kind IN ('reservation', 'payment', 'consent', 'queue_turn'))
        OR (NOT replyable AND reply_kind IS NULL)
    );
INSERT INTO request_engine.notification_purposes (key, category, priority, default_channels,
    allowed_channels, replyable, reply_kind, quiet_hours) VALUES
    ('queue_turn_day_before', 'reminders', 30, {_W}, {_ALL}, true, 'queue_turn', 'shift'),
    ('queue_session_delayed', 'transactional', 20, {_W}, {_ALL}, false, NULL, 'shift'),
    ('queue_turn_released', 'transactional', 15, {_W}, {_ALL}, false, NULL, 'shift');
"""

_TABLES_READ_WRITE = ("queue_sessions", "queue_session_day_counters")
_TABLES_APPEND_ONLY = ("queue_session_delays", "queue_entry_releases", "queue_turn_refusals")


def _security(table: str, privileges: str) -> str:
    return f"""
ALTER TABLE request_engine.{table} OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY {table}_tenant_policy ON request_engine.{table}
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.{table} FROM PUBLIC;
GRANT {privileges} ON TABLE request_engine.{table} TO request_engine_app;
GRANT ALL ON TABLE request_engine.{table} TO request_engine_admin;
"""


def _replace_guard() -> None:
    signature = "request_engine.guard_queue_entry_transition()"
    definition = str(
        op.get_bind()
        .execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": signature},
        )
        .scalar_one()
    )
    if definition.count(_GUARD_ANCHOR) != 1:
        raise RuntimeError(f"Expected unique migration anchor in {signature}")
    definition = definition.replace(_GUARD_ANCHOR, _GUARD_REPLACEMENT, 1)
    op.get_bind().exec_driver_sql(definition.replace("%", "%%"))


def upgrade() -> None:
    op.execute(_SESSIONS)
    op.execute(_POLICY)
    op.execute(_FACTS)
    for table in _TABLES_READ_WRITE:
        op.execute(_security(table, "SELECT, INSERT, UPDATE"))
    for table in _TABLES_APPEND_ONLY:
        op.execute(_security(table, "SELECT, INSERT"))
    op.execute(_TRIGGERS)
    _replace_guard()
    op.execute(_AUTHORITY)
    op.execute(_PURPOSES)


def downgrade() -> None:
    raise RuntimeError("queue sessions and later-day turns are history; roll forward")
