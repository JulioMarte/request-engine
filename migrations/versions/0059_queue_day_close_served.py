"""Queue day close: a called patient who was there ends the day as served.

Finding (simulated week, 2026-11-25): after a week the queue had 5 turns ``cancelled``,
2 ``no_show`` and 0 served, although those patients arrived, were called and were seen.
The office only says «llama al siguiente»; nobody starts or completes a ServiceSession,
so the end-of-day close found the turns still ``called`` and closed the present ones as
``cancelled`` («se fue sin consulta»). The owner's numbers were false.

Owner rule: at the day close a turn that was **called** and whose **arrival is
recorded** ends as served (``completed``); called but never arrived stays ``no_show``;
waiting turns end as they did (present -> ``cancelled``, remote never arrived ->
``no_show``).

Change: ``guard_queue_entry_transition`` additionally admits ``called -> completed``
only as the end-of-day close writes it: ``day_closed_at`` set in that same UPDATE, an
arrival recorded, and no execution timestamps (``service_started_at`` and
``completed_at`` stay NULL: there was no ServiceSession, so the coherence trigger
``assert_service_queue_coherence`` has nothing to compare and keeps refusing a
``completed`` entry that claims a start without a session). Every other rule is unchanged;
during the day a called entry still becomes ``serving`` / ``completed`` only through
Delivery's ServiceSession.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (the day close); Delivery keeps owning execution.
* Guarantees: INV-QUEUE-TURN-004 (restated: called and present -> completed at the close).
* Change class: CONTROLLED; one trigger function re-created from its current definition
  (same name, owner and trigger binding) with one more admitted transition.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged (the close runs under the service-queue
  row lock of the admission/call command or of the worker's queue-day stream).
* Tenant/RLS/roles: untouched.
* Roll-forward only; nothing is backfilled (turns already closed as ``cancelled`` are
  terminal history and stay).
* Falsification: tests/db/test_queue_turn_guards.py, tests/e2e/test_queue_turns_http.py.
"""

from alembic import op
from sqlalchemy import text

revision: str = "0059_queue_day_close_served"
down_revision: str | None = "0058_staff_capability_ceiling"
branch_labels: str | None = None
depends_on: str | None = None

_SIGNATURE = "request_engine.guard_queue_entry_transition()"
_ANCHOR = "(OLD.status = 'serving' AND NEW.status = 'completed')"
_REPLACEMENT = (
    "(OLD.status = 'serving' AND NEW.status = 'completed') OR\n"
    "        (OLD.status = 'called' AND NEW.status = 'completed'\n"
    "            AND OLD.day_closed_at IS NULL AND NEW.day_closed_at IS NOT NULL\n"
    "            AND NEW.arrived_at IS NOT NULL\n"
    "            AND NEW.service_started_at IS NULL AND NEW.completed_at IS NULL)"
)


def upgrade() -> None:
    bind = op.get_bind()
    definition = str(
        bind.execute(
            text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
            {"signature": _SIGNATURE},
        ).scalar_one()
    )
    if definition.count(_ANCHOR) != 1:
        raise RuntimeError(f"Expected unique migration anchor in {_SIGNATURE}")
    bind.exec_driver_sql(definition.replace(_ANCHOR, _REPLACEMENT, 1).replace("%", "%%"))


def downgrade() -> None:
    raise RuntimeError("the day-close served transition is history; roll forward")
