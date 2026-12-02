"""The business's sender per notice category or purpose (N3).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.6): the business chooses which number or inbox sends each category (payments from the
official number, appointments from the linked one). The engine keeps the choice as an
opaque ``sender_hint`` (an apps/channels inbox or connection reference it never
interprets): rules live in ``organization_delivery_settings.settings.senders`` (0040,
no DDL); this migration only lets a domain pass an explicit sender when it opens an
occurrence. ``notification_steps.sender_hint`` and ``communication_tasks.sender_hint``
exist since 0039.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications.
* Guarantees: INV-NOTIFICATION-PROGRAM-001 (sender copied to step and task, forwarded in
  the delivery hand-off); INV-TENANT-001 unchanged.
* Change class: CONTROLLED additive (one nullable column + CHECK).
* Roll-forward only; nothing is backfilled.
* Falsification: tests/db/test_notification_program_scheduler.py,
  tests/modules/communications/test_webhook_delivery_provider.py.
"""

from alembic import op

revision: str = "0043_notification_senders"
down_revision: str | None = "0042_tenant_controller_v19"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
ALTER TABLE request_engine.notification_occurrences
    ADD COLUMN sender_hint text,
    ADD CONSTRAINT notification_occurrences_sender_hint_check
        CHECK (sender_hint IS NULL OR length(sender_hint) BETWEEN 1 AND 128);
ALTER TABLE request_engine.notification_steps
    ADD CONSTRAINT notification_steps_sender_hint_check
        CHECK (sender_hint IS NULL OR length(sender_hint) BETWEEN 1 AND 128);
"""
    )


def downgrade() -> None:
    raise RuntimeError("roll forward")
