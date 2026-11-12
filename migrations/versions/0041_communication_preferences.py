"""Recipient preferences and consent per category and channel (N2).

Owner request (2026-11-12, `request-engine-app/docs/planes/notificaciones-genericas.md`
§2.4): a person can say «no me manden avisos de pago» by chat (the agent records it with
the holder's own authority) or staff record it; WhatsApp requires the source and date of
the consent. Transactional notices cannot be switched off.

* ``communication_preferences``: one row per (organization, party, category, channel);
  ``channel = '*'`` is the whole category. ``category`` is ``billing``, ``reminders`` or
  ``promotional`` (never ``transactional``: CHECK). ``opted_in``, ``consent_source``
  (``patient_chat`` / ``staff`` / ``integration`` / ``import``), ``consent_at``,
  ``evidence`` (an inbound message id, a note), ``recorded_by_principal_id``,
  ``revision``.
* The receivables opt-out (``receivable_reminder_opt_outs``, 0036) becomes a case of
  this: new opt-outs are written here as ``billing`` / ``*``; legacy rows are still read
  as a ``billing`` opt-out while no ``billing`` preference row exists for the Party
  (expand -> migrate lazily -> contract; nothing is copied under FORCE RLS here).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Communications. Receivables keeps its API and reads the preference
  through the Communications contract.
* Guarantees: new INV-COMMUNICATION-PREFERENCE-001; INV-RECEIVABLE-001 (opt-out) kept;
  INV-TENANT-001 (RLS).
* Change class: CONTROLLED additive.
* LOCK: the preference row (FOR UPDATE / primary key) in the setting command; the step
  fire reads it without lock (a concurrent opt-out commits before the fire reads it, or
  the written task is cancelled at dispatch by the same preference check).
* Roll-forward only.
* Falsification: tests/e2e/test_communication_preferences_http.py.
"""

from alembic import op

revision: str = "0041_communication_preferences"
down_revision: str | None = "0040_appointment_programs"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
CREATE TABLE request_engine.communication_preferences (
    organization_id uuid NOT NULL,
    party_id uuid NOT NULL,
    category text NOT NULL,
    channel text NOT NULL,
    opted_in boolean NOT NULL,
    consent_source text NOT NULL,
    consent_at timestamp with time zone NOT NULL,
    evidence text,
    recorded_by_principal_id uuid NOT NULL,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT communication_preferences_pkey
        PRIMARY KEY (organization_id, party_id, category, channel),
    CONSTRAINT communication_preferences_category_check
        CHECK (category IN ('billing', 'reminders', 'promotional')),
    CONSTRAINT communication_preferences_channel_check
        CHECK (channel IN ('*', 'whatsapp', 'sms', 'email', 'phone', 'voice')),
    CONSTRAINT communication_preferences_source_check
        CHECK (consent_source IN ('patient_chat', 'staff', 'integration', 'import')),
    CONSTRAINT communication_preferences_evidence_check
        CHECK (evidence IS NULL OR length(evidence) BETWEEN 1 AND 500),
    CONSTRAINT communication_preferences_revision_check CHECK (revision > 0),
    CONSTRAINT communication_preferences_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT communication_preferences_principal_fkey
        FOREIGN KEY (organization_id, recorded_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);

ALTER TABLE request_engine.communication_preferences OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.communication_preferences ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.communication_preferences FORCE ROW LEVEL SECURITY;
CREATE POLICY communication_preferences_tenant_policy
    ON request_engine.communication_preferences
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON TABLE request_engine.communication_preferences FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.communication_preferences
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.communication_preferences TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)


def downgrade() -> None:
    raise RuntimeError("consent records are evidence; roll forward")
