"""Quiet hours ``expire`` for the «no vino» offers and the waitlist offer.

Audit 2026-12-01 (owner delegate decision):

* ``queue_turn_no_show`` and ``appointment_no_show`` were ``shift``: their deadline is the
  end of the local day, before the window end (07:00), so ``decide_quiet_hours`` kept them
  and a «no vino» marked at 22:00 was sent at 22:00. A same-day rebook offer after 21:00
  is useless and intrusive: they now ``expire`` (dropped inside the window, never sent).
* ``slot_offer_available`` was ``shift`` with a 30-minute deadline, so it was always kept
  and sent at night. Queue no longer issues an offer inside the window (it schedules the
  offer for the window end when it is still worth it); a send that would still land
  inside the window (a late dispatch or a retry) is dropped instead of sent at night.

``expire`` was reserved since 0038 and used by no purpose; the dispatch-time decision
``expired_in_quiet_hours`` is new.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications (purpose rows, task decision vocabulary).
* Guarantees: N0 single source of the purpose catalog
  (tests/db/test_notification_purpose_catalog.py); INV-NO-SHOW-REBOOK-001 (restated);
  INV-DEFAULT-BOOKING-POLICY-001 (waitlist offers never sent inside quiet hours).
* Change class: CONTROLLED: three catalog rows change their quiet-hours behavior; one
  CHECK constraint admits one more value (replaced in place, same name).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged (decided in ``prepare_dispatch`` under
  the task row lock).
* Tenant/RLS/roles: untouched (the purpose catalog is platform reference data).
* Backfill: none; pending tasks follow the new rule at their next dispatch. Roll-forward
  only.
* Falsification: tests/db/test_notification_purpose_catalog.py,
  tests/db/test_quiet_hours.py, tests/e2e/test_no_show_rebook_notice_http.py.
"""

from alembic import op

revision: str = "0063_quiet_hours_expire"
down_revision: str | None = "0062_no_show_rebook_notices"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
UPDATE request_engine.notification_purposes
   SET quiet_hours = 'expire'
 WHERE key IN ('queue_turn_no_show', 'appointment_no_show', 'slot_offer_available');

ALTER TABLE request_engine.communication_tasks
    DROP CONSTRAINT communication_tasks_quiet_hours_decision_check,
    ADD CONSTRAINT communication_tasks_quiet_hours_decision_check CHECK (
        quiet_hours_decision IS NULL
        OR quiet_hours_decision = ANY (
            ARRAY[
                'deferred_to_window_end'::text,
                'kept_for_deadline'::text,
                'expired_in_quiet_hours'::text
            ]
        )
    );
"""


def upgrade() -> None:
    op.execute(_UPGRADE)


def downgrade() -> None:
    raise RuntimeError("quiet-hours behavior is history; roll forward")
