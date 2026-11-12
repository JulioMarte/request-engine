"""Appointments on the notification scheduler, the reply signal and delivery settings (N1).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.2, §2.8): appointment reminders, attendance requests and follow-up recalls move onto
the one notification scheduler (0039); the "unanswered attendance -> call" becomes an
engine step that only fires when the recipient did not reply, which needs a reply
signal the engine trusts (apps/channels reports it through the signed provider-event
callback) and a per-business switch for the voice channel.

Changes:

* ``notification_purposes``: new purpose ``attendance_confirmation_call`` (reminders,
  priority 30, default ``voice``, reply kind ``reservation``).
* ``notification_steps``: ``fire_at`` (the fire action's instant: early spread),
  ``task_dedupe_key`` (a domain's historical key), ``render_extra`` (per-step render
  keys), ``channel`` (pinned channel), ``unless_replied``; ``expires_at`` becomes
  nullable (open-ended follow-up recalls).
* ``notification_occurrences``: ``task_source_id`` (tasks keep ``Reservation`` +
  reservation id), ``task_not_before``, ``channel_policy`` (the service policy).
* ``communication_replies``: one row per reported reply (delivery x provider message),
  the fact the ``unless_replied`` condition reads.
* ``organization_delivery_settings``: one revisioned document per business; today the
  ``channels`` availability (voice is OFF unless switched on) and the attendance call
  delay. Absent row = defaults.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications. Booking owns whether an appointment step is due.
* Guarantees: INV-NOTIFICATION-PROGRAM-001 (extended), appointment reminder behavior
  (same instants, same dedupe keys, cancellation on cancel/move), INV-TENANT-001.
* Change class: CONTROLLED additive; one NOT NULL dropped (expires_at), its CHECK
  re-created accepting NULL.
* LOCK: unchanged (domain root -> occurrence/step rows -> tasks). A reply row is
  written in the provider-event transaction without locking the task.
* Roll-forward only; nothing is backfilled (existing steps keep NULL ``fire_at`` =
  ``due_at``; legacy eager appointment tasks keep their own dispatch actions).
* Falsification: tests/db/test_notification_program_scheduler.py,
  tests/db/test_appointment_notification_programs.py, tests/e2e/test_send_spreading.py.
"""

from alembic import op

revision: str = "0040_appointment_programs"
down_revision: str | None = "0039_notification_programs"
branch_labels: str | None = None
depends_on: str | None = None

_CHANNELS = "ARRAY['whatsapp', 'sms', 'email', 'phone', 'voice']"

_SCHEMA = f"""
INSERT INTO request_engine.notification_purposes (key, category, priority,
    default_channels, allowed_channels, replyable, reply_kind, quiet_hours)
VALUES ('attendance_confirmation_call', 'reminders', 30, ARRAY['voice'], {_CHANNELS},
    true, 'reservation', 'shift');

ALTER TABLE request_engine.notification_steps
    ADD COLUMN fire_at timestamp with time zone,
    ADD COLUMN task_dedupe_key text,
    ADD COLUMN render_extra jsonb DEFAULT '{{}}'::jsonb NOT NULL,
    ADD COLUMN channel text,
    ADD COLUMN unless_replied boolean DEFAULT false NOT NULL,
    ALTER COLUMN expires_at DROP NOT NULL,
    DROP CONSTRAINT notification_steps_window_check,
    ADD CONSTRAINT notification_steps_window_check
        CHECK (expires_at IS NULL OR expires_at > due_at),
    ADD CONSTRAINT notification_steps_fire_check
        CHECK (fire_at IS NULL OR fire_at <= due_at),
    ADD CONSTRAINT notification_steps_dedupe_check
        CHECK (task_dedupe_key IS NULL OR length(task_dedupe_key) BETWEEN 1 AND 250),
    ADD CONSTRAINT notification_steps_render_extra_check
        CHECK (jsonb_typeof(render_extra) = 'object'),
    ADD CONSTRAINT notification_steps_channel_check
        CHECK (channel IS NULL OR channel = ANY ({_CHANNELS}));

ALTER TABLE request_engine.notification_occurrences
    ADD COLUMN task_source_id uuid,
    ADD COLUMN task_not_before boolean DEFAULT false NOT NULL,
    ADD COLUMN channel_policy jsonb,
    ADD CONSTRAINT notification_occurrences_channel_policy_check
        CHECK (channel_policy IS NULL OR jsonb_typeof(channel_policy) = 'object');

CREATE TABLE request_engine.communication_replies (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    communication_task_id uuid NOT NULL,
    delivery_id uuid NOT NULL,
    provider_key text NOT NULL,
    provider_message_id text NOT NULL,
    received_at timestamp with time zone NOT NULL,
    recorded_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT communication_replies_pkey PRIMARY KEY (id),
    CONSTRAINT communication_replies_identity_key
        UNIQUE (organization_id, delivery_id, provider_message_id),
    CONSTRAINT communication_replies_text_check CHECK (
        length(provider_key) BETWEEN 1 AND 128
        AND length(provider_message_id) BETWEEN 1 AND 200
    ),
    CONSTRAINT communication_replies_task_fkey
        FOREIGN KEY (organization_id, communication_task_id)
        REFERENCES request_engine.communication_tasks (organization_id, id),
    CONSTRAINT communication_replies_delivery_fkey
        FOREIGN KEY (organization_id, delivery_id)
        REFERENCES request_engine.communication_deliveries (organization_id, id)
);
CREATE INDEX communication_replies_task_idx
    ON request_engine.communication_replies (organization_id, communication_task_id);

CREATE TABLE request_engine.organization_delivery_settings (
    organization_id uuid NOT NULL,
    settings jsonb NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    updated_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT organization_delivery_settings_pkey PRIMARY KEY (organization_id),
    CONSTRAINT organization_delivery_settings_document_check
        CHECK (jsonb_typeof(settings) = 'object'),
    CONSTRAINT organization_delivery_settings_revision_check CHECK (revision > 0),
    CONSTRAINT organization_delivery_settings_organization_fkey
        FOREIGN KEY (organization_id) REFERENCES request_engine.organizations (id),
    CONSTRAINT organization_delivery_settings_principal_fkey
        FOREIGN KEY (organization_id, updated_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
"""

_TABLES = ("communication_replies", "organization_delivery_settings")


def _security(table: str) -> str:
    return f"""
ALTER TABLE request_engine.{table} OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY {table}_tenant_policy ON request_engine.{table}
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.{table} FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.{table} TO request_engine_app;
GRANT ALL ON TABLE request_engine.{table} TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)
    for table in _TABLES:
        op.execute(_security(table))


def downgrade() -> None:
    raise RuntimeError("replies and delivery settings are history; roll forward")
