"""Who an appointment is for: a patient or a visitador médico.

Owner decision (2026-11-20): the desk (or the assistant for the team) may book an appointment
for a visitador médico with the same flow as a patient's, marked with a toggle; when that
visitor arrives and is checked in, the queue treats the turn as a ``visitor`` turn (the
doctor's ``visitor_slot`` rule orders it and the desk can move it like any other).

Changes (Booking owns the column; Queue reads it at admission):

* ``reservations.visit_kind`` (``patient`` | ``medical_visitor``; default ``patient``).
* ``request_read.reservation_status_v1``, ``reservation_day_v1`` and
  ``reservation_calendar_v1`` are re-created from their INSTALLED definitions (like 0023,
  so its attendance narrowing after a subject change is kept) with ``r.visit_kind``
  appended as the last column (``CREATE OR REPLACE VIEW`` only appends a column; owner,
  grants and ``security_invoker`` stay).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Booking (reservation). Queue reads the column at admission only.
* Guarantees: INV-TENANT-001 unchanged (same table and RLS; the views keep their
  ``security_invoker`` options). Capacity, claims and the booking lock order are untouched.
* Change class: CONTROLLED additive (one column with a default, one CHECK on it, three
  read views appending one column each).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: ``appointments.book`` writes the column in its
  existing INSERT; ``queue.check_in``/``queue.join`` read it while they already hold the
  reservation FOR SHARE and append a ``visitor`` priority fact in the same transaction.
* Backfill: none (``patient`` = every existing appointment).
* Roll-forward only.
* Falsification: tests/e2e/test_appointment_visit_kind_http.py (and
  tests/e2e/test_reservation_subject_change_http.py keeps proving 0023's narrowing).
"""

from alembic import op
from sqlalchemy import text

revision: str = "0057_reservation_visit_kind"
down_revision: str | None = "0056_queue_policy_visitor_slot"
branch_labels: str | None = None
depends_on: str | None = None

_COLUMN = """
ALTER TABLE request_engine.reservations
    ADD COLUMN visit_kind text DEFAULT 'patient' NOT NULL,
    ADD CONSTRAINT reservations_visit_kind_check
        CHECK (visit_kind IN ('patient', 'medical_visitor'));
"""

_VIEWS = (
    "request_read.reservation_status_v1",
    "request_read.reservation_day_v1",
    "request_read.reservation_calendar_v1",
)
# pg_get_viewdef(pretty) ends the top-level select list with the first "\n   FROM ", followed
# by the reservations relation aliased «r» (qualified under search_path pg_catalog).
_TOP_FROM = "\n   FROM request_engine.reservations r"


def _append_visit_kind(view: str) -> None:
    bind = op.get_bind()
    bind.exec_driver_sql("SET LOCAL search_path TO pg_catalog")
    definition = str(
        bind.execute(
            text("SELECT pg_get_viewdef(CAST(:view AS regclass), true)"), {"view": view}
        ).scalar_one()
    )
    options = bind.execute(
        text("SELECT reloptions FROM pg_class WHERE oid = CAST(:view AS regclass)"),
        {"view": view},
    ).scalar_one()
    at = definition.find("\n   FROM ")
    if at < 0 or not definition.startswith(_TOP_FROM, at) or "visit_kind" in definition:
        raise RuntimeError(f"Unexpected installed definition of {view}")
    definition = f"{definition[:at]},\n    r.visit_kind{definition[at:]}"
    with_clause = f" WITH ({', '.join(options)})" if options else ""
    bind.exec_driver_sql(
        f"CREATE OR REPLACE VIEW {view}{with_clause} AS {definition}".replace("%", "%%")
    )
    bind.exec_driver_sql("RESET search_path")


def upgrade() -> None:
    op.execute(_COLUMN)
    for view in _VIEWS:
        _append_visit_kind(view)


def downgrade() -> None:
    raise RuntimeError("reservation visit_kind is roll-forward only")
