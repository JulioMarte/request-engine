"""The owner's rough minutes per patient and the visitadores médicos, in the turn policy.

Owner decision (2026-11-17): the guided setup asks, as an optional improvement, «más o menos
cuánto tarda con cada paciente» (e.g. 15 to 30 minutes), whether the doctor receives
visitadores médicos and about how long each one takes. The first answer is the starting point
of the estimator (instead of the general average) until the queue's own calls replace it; the
visitor facts let the owner reports count visitors and the time they took.

Changes (Queue owns every column):

* ``service_queue_policies.minutes_per_patient`` (NULL = not said; 3..240): the estimator's
  prior when set, before the service's configured duration and the general average.
* ``service_queue_policies.receives_visitors`` (default true, the behavior until now).
* ``service_queue_policies.visitor_minutes`` (NULL = not said; 1..120): informational, read
  by the owner's assistant and the panel.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (policy).
* Guarantees: INV-TENANT-001 unchanged (same table, same RLS); no order or admission rule
  reads the new columns.
* Change class: CONTROLLED additive (two nullable columns, one column with a default, three
  CHECKs on the new columns only).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged (``queue.configure_policy`` locks the queue
  row, then the policy row).
* Backfill: none (NULL / true = today's behavior).
* Roll-forward only.
* Falsification: tests/modules/queue/test_turn_estimate.py,
  tests/e2e/test_queue_turns_http.py (policy round trip and inheritance).
"""

from alembic import op
from sqlalchemy import text

revision: str = "0055_queue_policy_visit_minutes"
down_revision: str | None = "0054_tenant_controller_v20"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
ALTER TABLE request_engine.service_queue_policies
    ADD COLUMN minutes_per_patient integer,
    ADD COLUMN receives_visitors boolean DEFAULT true NOT NULL,
    ADD COLUMN visitor_minutes integer,
    ADD CONSTRAINT service_queue_policies_minutes_per_patient_check
        CHECK (minutes_per_patient IS NULL OR minutes_per_patient BETWEEN 3 AND 240),
    ADD CONSTRAINT service_queue_policies_visitor_minutes_check
        CHECK (visitor_minutes IS NULL OR visitor_minutes BETWEEN 1 AND 120);
"""


def upgrade() -> None:
    op.execute(text(_UPGRADE))


def downgrade() -> None:
    raise RuntimeError("queue policy columns are roll-forward only")
