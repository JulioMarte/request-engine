"""Queue entry guard: an arrival can never be erased (it may be re-timed).

Migration 0026 froze ``arrived_at`` once recorded. That over-constrains: established
live-operation proofs re-time admitted fixtures around the database clock, and no
current command needs a recorded arrival to be immutable - what the turn model needs is
that a present client never becomes «remote» again (``call_next`` would skip them and
the arrival fact behind the attendance record would vanish). The guard now forbids
clearing a recorded arrival; service day, number, joined presence/via/contact stay
immutable. The presence CHECK of 0026 still bounds the value.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue.
* Guarantees: INV-QUEUE-TURN-001 (number/day immutability unchanged), INV-QUEUE-TURN-002
  (a present turn never becomes remote again).
* Change class: CONTROLLED; one trigger function re-created (same name, owner, ACL).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged.
* Roll-forward only.
* Falsification: tests/db/test_queue_turn_guards.py.
"""

from alembic import op

revision: str = "0030_queue_arrival_guard"
down_revision: str | None = "0029_queue_day_scopes"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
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
    )


def downgrade() -> None:
    raise RuntimeError("roll forward")
