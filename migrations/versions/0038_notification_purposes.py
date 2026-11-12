"""Notification purpose catalog as data (N0, design notificaciones genéricas §2.1).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`):
every notification purpose is described once, as data, instead of being copied into a
dozen closed lists. The Python catalog
(`modules/communications/domain/purpose_catalog.py`) is the source of truth; this table
is its database projection so SQL can reference purposes (foreign keys) and read their
quiet-hours behavior. `tests/db/test_notification_purpose_catalog.py` fails when the two
drift. The render_context JSON Schemas are contract documentation for apps/channels and
live in the Python catalog and `docs/contracts/notification-purposes.json`, not here.

* ``notification_purposes``: global engine reference data (no organization column, no
  RLS: identical for every tenant). The app login may only SELECT it; rows change only
  through migrations.
* ``organization_channel_policies.purpose``: the closed CHECK list (last widened by
  0036) is replaced by a foreign key to the catalog, so a new purpose needs one catalog
  row instead of a CHECK rewrite.

Every row reproduces today's behavior (no behavior change): the 20 purposes of
``ChannelPolicyPurpose``; ``always_shift`` exactly for ``follow_up_due``,
``reservation_changed`` and ``reservation_cancelled``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications.
* Guarantees: INV-CHANNEL-PURPOSE-DISABLED-001 unchanged (same purpose set, FK instead
  of CHECK); INV-TENANT-001 unaffected (global read-only reference table).
* Change class: CONTROLLED additive. New reference table, one CHECK -> FK swap over the
  identical value set (existing rows all satisfy it; validated by the FK creation).
* No locks beyond the DDL; no backfill. Roll-forward only.
* Falsification: tests/db/test_notification_purpose_catalog.py,
  tests/db/test_v3_runtime_privilege_contract.py.
"""

from alembic import op

revision: str = "0038_notification_purposes"
down_revision: str | None = "0037_tenant_controller_v18"
branch_labels: str | None = None
depends_on: str | None = None

_S = "ARRAY['whatsapp','sms','email']"
_W = "ARRAY['whatsapp']"
_ALL = "ARRAY['whatsapp','sms','email','phone','voice']"

# (key, category, priority, default_channels, reply_kind, quiet_hours). Written out,
# never computed from the Python catalog (a migration must not change with later code).
_ROWS: tuple[tuple[str, str, int, str, str | None, str], ...] = (
    ("appointment_confirmation", "transactional", 35, _S, "reservation", "shift"),
    ("appointment_reminder", "reminders", 30, _S, "reservation", "shift"),
    ("attendance_confirmation_request", "reminders", 30, _S, "reservation", "shift"),
    ("slot_offer_available", "transactional", 40, _S, None, "shift"),
    ("operational_recovery_impact", "transactional", 20, _S, None, "shift"),
    ("operational_recovery_rescheduled", "transactional", 20, _S, None, "shift"),
    ("third_party_consent", "transactional", 35, _W, "consent", "shift"),
    ("reservation_changed", "transactional", 20, _S, "reservation", "always_shift"),
    ("reservation_cancelled", "transactional", 20, _S, "reservation", "always_shift"),
    ("follow_up_due", "reminders", 70, _S, "reservation", "always_shift"),
    ("queue_turn_approaching", "reminders", 25, _W, None, "shift"),
    ("queue_turn_window_changed", "transactional", 25, _W, None, "shift"),
    ("queue_turn_next", "transactional", 15, _W, None, "shift"),
    ("queue_called", "transactional", 10, _W, None, "shift"),
    ("queue_doctor_delayed", "transactional", 20, _W, None, "shift"),
    ("queue_day_cancelled", "transactional", 15, _W, None, "shift"),
    ("queue_hold_return", "transactional", 10, _W, None, "shift"),
    ("payment_due_soon", "billing", 60, _S, "payment", "shift"),
    ("payment_due_today", "billing", 55, _S, "payment", "shift"),
    ("payment_overdue", "billing", 50, _S, "payment", "shift"),
)

_SCHEMA = """
CREATE TABLE request_engine.notification_purposes (
    key text NOT NULL,
    category text NOT NULL,
    priority integer NOT NULL,
    default_channels text[] NOT NULL,
    allowed_channels text[] NOT NULL,
    replyable boolean NOT NULL,
    reply_kind text,
    quiet_hours text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT notification_purposes_pkey PRIMARY KEY (key),
    CONSTRAINT notification_purposes_key_check CHECK (key ~ '^[a-z][a-z0-9_]{2,63}$'),
    CONSTRAINT notification_purposes_category_check
        CHECK (category IN ('transactional', 'billing', 'reminders', 'promotional')),
    CONSTRAINT notification_purposes_priority_check CHECK (priority BETWEEN 0 AND 100),
    CONSTRAINT notification_purposes_channels_check CHECK (
        cardinality(default_channels) > 0
        AND default_channels <@ allowed_channels
        AND allowed_channels <@ ARRAY['whatsapp', 'sms', 'email', 'phone', 'voice']
    ),
    CONSTRAINT notification_purposes_reply_check CHECK (
        (replyable AND reply_kind IN ('reservation', 'payment', 'consent'))
        OR (NOT replyable AND reply_kind IS NULL)
    ),
    CONSTRAINT notification_purposes_quiet_hours_check
        CHECK (quiet_hours IN ('shift', 'always_shift', 'expire'))
);
ALTER TABLE request_engine.notification_purposes OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.notification_purposes FROM PUBLIC;
GRANT SELECT ON TABLE request_engine.notification_purposes TO request_engine_app;
GRANT ALL ON TABLE request_engine.notification_purposes TO request_engine_admin;
"""


def _insert(row: tuple[str, str, int, str, str | None, str]) -> str:
    key, category, priority, channels, reply_kind, quiet = row
    reply = "NULL" if reply_kind is None else f"'{reply_kind}'"
    return (
        "INSERT INTO request_engine.notification_purposes (key, category, priority, "
        "default_channels, allowed_channels, replyable, reply_kind, quiet_hours) VALUES "
        f"('{key}', '{category}', {priority}, {channels}, {_ALL}, "
        f"{'true' if reply_kind else 'false'}, {reply}, '{quiet}');"
    )


def upgrade() -> None:
    op.execute(_SCHEMA)
    op.execute("\n".join(_insert(row) for row in _ROWS))
    op.execute(
        """
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_fkey
        FOREIGN KEY (purpose) REFERENCES request_engine.notification_purposes (key);
"""
    )


def downgrade() -> None:
    raise RuntimeError("the notification purpose catalog is current schema; roll forward")
