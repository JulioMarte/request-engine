"""Two notification purposes for the same-day rebook offer after «no vino».

Owner decision (2026-11-30): after a patient is marked «no vino» the patient gets ONE
blame-free WhatsApp message the same day offering another day; never on a day the office
closed, never when the team cancelled, never twice for the same visit. The reply is linked
to the turn / appointment so the assistant offers the days with room.

* ``queue_turn_no_show``: a called turn marked ``no_show`` by the desk
  (``queue.entry_no_show.v1``); reply kind ``queue_turn``.
* ``appointment_no_show``: an appointment recorded as a no-show
  (``reservation.no_show_recorded.v1``); reply kind ``reservation``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications (purpose rows). Queue and Booking facts are unchanged.
* Guarantees: N0 single source of the purpose catalog
  (tests/db/test_notification_purpose_catalog.py); INV-NO-SHOW-REBOOK-001 (new).
* Change class: CONTROLLED additive: two catalog rows, no constraint change (both reply
  kinds already exist).
* Backfill: none (nothing is told about past no-shows). Roll-forward only.
* Falsification: tests/db/test_notification_purpose_catalog.py,
  tests/e2e/test_no_show_rebook_notice_http.py.
"""

from alembic import op

revision: str = "0062_no_show_rebook_notices"
down_revision: str | None = "0061_tenant_controller_v21"
branch_labels: str | None = None
depends_on: str | None = None

_W = "ARRAY['whatsapp']"
_ALL = "ARRAY['whatsapp','sms','email','phone','voice']"

_PURPOSES = f"""
INSERT INTO request_engine.notification_purposes (key, category, priority, default_channels,
    allowed_channels, replyable, reply_kind, quiet_hours) VALUES
    ('queue_turn_no_show', 'transactional', 45, {_W}, {_ALL}, true, 'queue_turn', 'shift'),
    ('appointment_no_show', 'transactional', 45, {_W}, {_ALL}, true, 'reservation', 'shift');
"""


def upgrade() -> None:
    op.execute(_PURPOSES)


def downgrade() -> None:
    raise RuntimeError("notification purposes are history; roll forward")
