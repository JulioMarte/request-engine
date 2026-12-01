"""A freed time remembers its service's minimum lead (waitlist offers and quiet hours).

Audit 2026-12-01 (owner delegate decision): a waitlist offer is never sent inside the
organization's patient quiet hours. When a time is freed (or the next candidate would be
offered) inside the window, Queue schedules the offer for the window end, and only when
``window end + offer window <= slot start - minimum lead``; otherwise nothing is offered.
The minimum lead (``slot_recovery.minimum_lead_minutes`` of the released Reservation's
booking policy) was only known when the release was handled; the next-candidate path
(an expiry or a decline, possibly at night) did not have it. The opportunity now stores
it when it is opened.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Queue (SlotOpportunity).
* Guarantees: INV-DEFAULT-BOOKING-POLICY-001 (restated: offers never inside quiet hours).
* Change class: CONTROLLED additive: one NOT NULL column with a constant default (no table
  rewrite on PostgreSQL 18) and a CHECK.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: unchanged; written once by the INSERT that opens the
  opportunity, read under the opportunity row lock.
* Tenant/RLS/roles: table-level grants and policies cover the new column.
* Backfill: existing opportunities get 0 (no lead beyond the slot start, today's
  behavior for them). Roll-forward only.
* Falsification: tests/integration/v3_reservation_lifecycle/test_waitlist_quiet_hours.py.
"""

from alembic import op

revision: str = "0064_slot_opportunity_lead"
down_revision: str | None = "0063_quiet_hours_expire"
branch_labels: str | None = None
depends_on: str | None = None

_UPGRADE = """
ALTER TABLE request_engine.slot_opportunities
    ADD COLUMN minimum_lead_minutes integer NOT NULL DEFAULT 0,
    ADD CONSTRAINT slot_opportunities_minimum_lead_minutes_check
        CHECK (minimum_lead_minutes >= 0);
"""


def upgrade() -> None:
    op.execute(_UPGRADE)


def downgrade() -> None:
    raise RuntimeError("slot opportunity history is roll-forward only")
