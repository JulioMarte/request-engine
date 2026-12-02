"""When the doctor receives the visitadores médicos, in the turn policy.

Owner decision (2026-11-17, same day as 0055): the way visitors are received must fit each
doctor. Besides «no los recibe» (``receives_visitors``) a doctor receives them between
patients (one every ``visitor_every_n_patients``, the behavior until now), all before the
patients when the session starts, or all after the patients at the end.

Changes (Queue owns the column):

* ``service_queue_policies.visitor_slot`` (``between`` | ``start`` | ``end``; default
  ``between``, today's order). The calling order reads it for ``visitor`` turns only.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (policy and calling order).
* Guarantees: INV-TENANT-001 unchanged (same table, same RLS). The order of a day without a
  visitor turn is unchanged byte for byte (``derive_turn_order``).
* Change class: CONTROLLED additive (one column with a default, one CHECK on it).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged (``queue.configure_policy`` locks the queue
  row, then the policy row).
* Backfill: none (``between`` = today's behavior).
* Roll-forward only.
* Falsification: tests/modules/queue/test_turn_ordering.py (start/end),
  tests/e2e/test_queue_visit_minutes_http.py (round trip and inheritance).
"""

from alembic import op
from sqlalchemy import text

revision: str = "0056_queue_policy_visitor_slot"
down_revision: str | None = "0055_queue_policy_visit_minutes"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
ALTER TABLE request_engine.service_queue_policies
    ADD COLUMN visitor_slot text DEFAULT 'between' NOT NULL,
    ADD CONSTRAINT service_queue_policies_visitor_slot_check
        CHECK (visitor_slot IN ('between', 'start', 'end'));
"""


def upgrade() -> None:
    op.execute(text(_UPGRADE))


def downgrade() -> None:
    raise RuntimeError("queue policy columns are roll-forward only")
