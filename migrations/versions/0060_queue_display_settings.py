"""Waiting-room screen settings of a queue and numbering per day across sessions.

Owner decision (2026-11-26, ``request-engine-app/docs/planes/pantalla-de-sala-de-espera.md``
§12-§13.4): a television in the waiting room shows each doctor's queue («B7 → Consultorio
3, Dra. Núñez»). Each queue gets its screen settings and the turn number may stop
restarting in every session (tanda), because a screen showing a second «B3» in the
afternoon confuses the room.

Changes (Queue owns every object):

* ``service_queues.display_code``: 1-2 capital letters shown before the number («B7»);
  NULL = the bare number. Unique among the organization's *active* queues
  (``service_queues_display_code_uq``, partial): two queues of one business never show
  the same letter; a closed queue keeps its code as history and cannot be reopened while
  another active queue uses it.
* ``service_queues.room_label``: where the patient goes («Consultorio 3»), 1-40
  characters, trimmed; NULL = not shown.
* ``service_queues.ticket_numbering``: ``per_session`` (default, every existing queue:
  the behaviour of 0053, unchanged) or ``per_day``.
* ``service_queues.display_names``: ``none`` (default: the screen shows only the code)
  or ``short`` (code and a short name computed by the engine, «Rosa P.»).
* ``service_queues.resource_id`` already exists (0026, same-tenant composite foreign
  key); it becomes settable through ``queue_display_settings_set``.
* ``assign_queue_ticket_number``: a turn **with a session** of a ``per_day`` queue takes
  its number from the day counter (``queue_day_counters``), never below a number already
  given that day, so the number continues across the day's sessions. Every other path
  (no session; ``per_session``) is the 0053 text unchanged.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue.
* Guarantees: INV-QUEUE-TURN-001 (number never reused, consecutive under concurrency:
  the per-day path serializes on the day-counter row exactly like a queue without
  sessions), INV-QUEUE-SESSION-001 restated (numbers restart per session only for
  ``per_session``), INV-QUEUE-DISPLAY-001 (display code unique among active queues).
* Change class: CONTROLLED additive. Four nullable/defaulted columns (metadata-only on
  PostgreSQL 18), four CHECKs valid for every existing row (NULL / default), one partial
  unique index over rows that are all NULL today, one trigger function replaced with the
  same signature, owner and binding.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: admissions keep the service-queue row as first lock;
  the counter row is locked inside the INSERT (queue -> counter). Changing
  ``ticket_numbering`` locks the same queue row, so an admission sees the old or the new
  mode, never half. The «never below a number already given» floor makes a mid-day
  switch from ``per_session`` to ``per_day`` keep numbers unique for the day.
* Tenant/RLS/roles: no new table; ``service_queues`` grants and RLS untouched.
* Backfill: none (defaults reproduce today's behaviour).
* Roll-forward only.
* Falsification: tests/db/test_queue_display_settings.py,
  tests/e2e/test_queue_display_http.py.
"""

from alembic import op

revision: str = "0060_queue_display_settings"
down_revision: str | None = "0059_queue_day_close_served"
branch_labels: str | None = None
depends_on: str | None = None

_COLUMNS = """
ALTER TABLE request_engine.service_queues
    ADD COLUMN display_code text,
    ADD COLUMN room_label text,
    ADD COLUMN ticket_numbering text DEFAULT 'per_session' NOT NULL,
    ADD COLUMN display_names text DEFAULT 'none' NOT NULL,
    ADD CONSTRAINT service_queues_display_code_check
        CHECK (display_code IS NULL OR display_code ~ '^[A-Z]{1,2}$'),
    ADD CONSTRAINT service_queues_room_label_check
        CHECK (room_label IS NULL
               OR (room_label = btrim(room_label) AND char_length(room_label) BETWEEN 1 AND 40)),
    ADD CONSTRAINT service_queues_ticket_numbering_check
        CHECK (ticket_numbering IN ('per_session', 'per_day')),
    ADD CONSTRAINT service_queues_display_names_check
        CHECK (display_names IN ('none', 'short'));

CREATE UNIQUE INDEX service_queues_display_code_uq
    ON request_engine.service_queues USING btree (organization_id, display_code)
    WHERE active AND display_code IS NOT NULL;
"""

_TRIGGER = """
CREATE OR REPLACE FUNCTION request_engine.assign_queue_ticket_number()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    v_per_day boolean := false;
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
    IF NEW.queue_session_id IS NOT NULL THEN
        SELECT q.ticket_numbering = 'per_day' INTO v_per_day
          FROM request_engine.service_queues q
         WHERE q.organization_id = NEW.organization_id AND q.id = NEW.service_queue_id;
    END IF;
    IF NEW.queue_session_id IS NULL THEN
        INSERT INTO request_engine.queue_day_counters AS c
               (organization_id, service_queue_id, service_date, last_number)
        VALUES (NEW.organization_id, NEW.service_queue_id, NEW.service_date, 1)
        ON CONFLICT (organization_id, service_queue_id, service_date)
        DO UPDATE SET last_number = c.last_number + 1, updated_at = clock_timestamp()
        RETURNING last_number INTO NEW.ticket_number;
    ELSIF v_per_day THEN
        -- One number for the whole day (waiting-room screen): the day counter, never
        -- below a number the day already gave (a mid-day switch from per_session).
        INSERT INTO request_engine.queue_day_counters AS c
               (organization_id, service_queue_id, service_date, last_number)
        VALUES (NEW.organization_id, NEW.service_queue_id, NEW.service_date,
                COALESCE((SELECT max(e.ticket_number) FROM request_engine.queue_entries e
                           WHERE e.organization_id = NEW.organization_id
                             AND e.service_queue_id = NEW.service_queue_id
                             AND e.service_date = NEW.service_date), 0) + 1)
        ON CONFLICT (organization_id, service_queue_id, service_date)
        DO UPDATE SET last_number = GREATEST(
                          c.last_number,
                          COALESCE((SELECT max(e.ticket_number)
                                      FROM request_engine.queue_entries e
                                     WHERE e.organization_id = c.organization_id
                                       AND e.service_queue_id = c.service_queue_id
                                       AND e.service_date = c.service_date), 0)) + 1,
                      updated_at = clock_timestamp()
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


def upgrade() -> None:
    op.execute(_COLUMNS)
    op.execute(_TRIGGER)


def downgrade() -> None:
    raise RuntimeError("queue display settings are roll-forward only")
