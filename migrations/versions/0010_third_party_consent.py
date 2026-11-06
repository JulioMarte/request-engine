"""Holder consent for an appointment change a third party asked for (F1).

Product need: "Soy la esposa de Juan, muévele la cita al jueves". The third party
has no authority, so nothing may change yet. The engine records the request, asks
the holder through the holder's own possession-verified WhatsApp contact point
(communication purpose ``third_party_consent``) and, only when the holder answers
yes from that contact point before the expiry, executes the Booking command with
the holder's own authority. The audit keeps who asked and on whose behalf.

Change (expand-only):

* new ``request_engine.third_party_consent_requests`` (Requests module envelope):
  target Reservation and expected revision, holder Party, the requester as an
  attested inbound contact and/or resolved Party plus a declared display name,
  the action (``cancel``/``reschedule``) and its frozen parameters, the pinned
  holder contact point, ``expires_at`` and the outcome
  (``pending -> accepted|declined|expired``, ``accepted -> executed|execution_failed``);
* ``organization_channel_policies_purpose_check`` gains ``third_party_consent``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Requests (consent envelope). Booking stays the owner of the
  Reservation mutation; Communications owns the delivery intent.
* Guarantees: INV-AUTHORITY-001, INV-TENANT-001, INV-IDEMPOTENCY-001,
  INV-PROVENANCE-001 and the new INV-THIRD-PARTY-CONSENT-001.
* Change class: CONTROLLED additive. New table, trigger function and indexes; one
  CHECK replaced by a strict superset.
* Structural backstops: composite tenant FKs to reservations, parties, contact
  points and principals; requester contact pair all-or-none; expiry after
  creation and at most 7 days later; status/timestamp shape CHECK; a transition
  guard (only the lifecycle edges above, immutable request facts, terminal rows
  frozen); exact revision step; partial unique index allowing at most one live
  (pending/accepted) consent request per Reservation.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT (Python): create READs the Reservation via
  Booking, LOCKs the holder contact point FOR SHARE, expires stale live rows of
  that Reservation, WRITEs the envelope and the communication intent and EMITs
  audit + outbox in one transaction. Respond LOCKs the envelope FOR UPDATE and the
  holder authority (``lock_inbound_contact_party_authority``) FOR SHARE, records the
  answer, commits, then asks Booking (its own transaction, derived idempotency key)
  and records the outcome. An ``accepted`` row without an outcome is the
  reconciliation state: replaying the respond command drives it to a terminal
  outcome without a second Booking effect.
* Tenant/RLS/roles: ENABLE + FORCE RLS, standard tenant policy;
  ``request_engine_app`` SELECT/INSERT/UPDATE, ``request_engine_admin`` ALL.
* Failure/concurrency: two concurrent creates for one Reservation -> one winner
  (23505); two concurrent answers -> serialized by the row lock, the loser sees a
  non-pending row.
* Roll-forward only: downgrade refused.
* Falsification: tests/db/test_party_third_party_authority.py and
  tests/e2e/test_third_party_authority_http.py.
"""

from alembic import op

revision: str = "0010_third_party_consent"
down_revision: str | None = "0009_party_third_party_authority"
branch_labels: str | None = None
depends_on: str | None = None

_PURPOSES = (
    "'appointment_confirmation'::text, 'appointment_reminder'::text, "
    "'attendance_confirmation_request'::text, 'slot_offer_available'::text, "
    "'operational_recovery_impact'::text, 'operational_recovery_rescheduled'::text"
)

_TABLE = """
CREATE TABLE request_engine.third_party_consent_requests (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    reservation_id uuid NOT NULL,
    expected_reservation_revision bigint NOT NULL,
    holder_party_id uuid NOT NULL,
    holder_contact_point_id uuid NOT NULL,
    requester_party_id uuid,
    requester_contact_channel text,
    requester_contact_value text,
    requester_display_name text,
    action text NOT NULL,
    action_parameters jsonb DEFAULT '{}'::jsonb NOT NULL,
    status text DEFAULT 'pending' NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    created_by_principal_id uuid NOT NULL,
    responded_at timestamp with time zone,
    responded_by_principal_id uuid,
    outcome_code text,
    outcome_reservation_revision bigint,
    completed_at timestamp with time zone,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT third_party_consent_requests_pkey PRIMARY KEY (id),
    CONSTRAINT third_party_consent_requests_organization_id_id_key
        UNIQUE (organization_id, id),
    CONSTRAINT third_party_consent_requests_action_check
        CHECK (action IN ('cancel', 'reschedule')),
    CONSTRAINT third_party_consent_requests_parameters_check
        CHECK (jsonb_typeof(action_parameters) = 'object'),
    CONSTRAINT third_party_consent_requests_expected_revision_check
        CHECK (expected_reservation_revision > 0),
    CONSTRAINT third_party_consent_requests_requester_contact_check CHECK (
        (requester_contact_channel IS NULL) = (requester_contact_value IS NULL)
        AND (requester_contact_channel IS NULL
             OR requester_contact_channel IN ('whatsapp', 'phone', 'email'))
    ),
    CONSTRAINT third_party_consent_requests_requester_known_check CHECK (
        requester_party_id IS NOT NULL
        OR requester_contact_channel IS NOT NULL
        OR requester_display_name IS NOT NULL
    ),
    CONSTRAINT third_party_consent_requests_requester_not_holder_check
        CHECK (requester_party_id IS NULL OR requester_party_id <> holder_party_id),
    CONSTRAINT third_party_consent_requests_display_name_check CHECK (
        requester_display_name IS NULL
        OR (requester_display_name = btrim(requester_display_name)
            AND char_length(requester_display_name) BETWEEN 1 AND 120)
    ),
    CONSTRAINT third_party_consent_requests_status_check CHECK (
        status IN ('pending', 'accepted', 'declined', 'expired', 'executed',
                   'execution_failed')
    ),
    CONSTRAINT third_party_consent_requests_expiry_check CHECK (
        expires_at > created_at AND expires_at <= created_at + interval '7 days'
    ),
    CONSTRAINT third_party_consent_requests_shape_check CHECK (
        (status IN ('pending', 'expired')) = (responded_at IS NULL)
        AND (responded_at IS NULL) = (responded_by_principal_id IS NULL)
        AND (status IN ('pending', 'accepted')) = (completed_at IS NULL)
        AND (status IN ('executed', 'execution_failed', 'expired', 'declined'))
            = (outcome_code IS NOT NULL)
        AND (outcome_reservation_revision IS NULL OR status = 'executed')
    ),
    CONSTRAINT third_party_consent_requests_revision_check CHECK (revision > 0),
    CONSTRAINT third_party_consent_requests_reservation_fkey
        FOREIGN KEY (organization_id, reservation_id)
        REFERENCES request_engine.reservations (organization_id, id),
    CONSTRAINT third_party_consent_requests_holder_fkey
        FOREIGN KEY (organization_id, holder_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT third_party_consent_requests_holder_contact_fkey
        FOREIGN KEY (organization_id, holder_contact_point_id)
        REFERENCES request_engine.party_contact_points (organization_id, id),
    CONSTRAINT third_party_consent_requests_requester_fkey
        FOREIGN KEY (organization_id, requester_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT third_party_consent_requests_created_by_fkey
        FOREIGN KEY (organization_id, created_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT third_party_consent_requests_responded_by_fkey
        FOREIGN KEY (organization_id, responded_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
ALTER TABLE request_engine.third_party_consent_requests OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.third_party_consent_requests ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.third_party_consent_requests FORCE ROW LEVEL SECURITY;
CREATE POLICY third_party_consent_requests_tenant_policy
    ON request_engine.third_party_consent_requests
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE UNIQUE INDEX third_party_consent_requests_live_reservation_uq
    ON request_engine.third_party_consent_requests
    USING btree (organization_id, reservation_id)
    WHERE status IN ('pending', 'accepted');
CREATE INDEX third_party_consent_requests_holder_idx
    ON request_engine.third_party_consent_requests
    USING btree (organization_id, holder_party_id, created_at, id);

CREATE FUNCTION request_engine.guard_third_party_consent_transition() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
DECLARE
    v_mutable text[] := ARRAY['status', 'responded_at', 'responded_by_principal_id',
                              'outcome_code', 'outcome_reservation_revision',
                              'completed_at', 'revision', 'updated_at'];
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'third-party consent requests are history'
            USING ERRCODE = '23514';
    END IF;
    IF (to_jsonb(OLD) - v_mutable) IS DISTINCT FROM (to_jsonb(NEW) - v_mutable) THEN
        RAISE EXCEPTION 'third-party consent request facts are immutable'
            USING ERRCODE = '23514';
    END IF;
    IF NOT (
        (OLD.status = 'pending' AND NEW.status IN ('accepted', 'declined', 'expired'))
        OR (OLD.status = 'accepted' AND NEW.status IN ('executed', 'execution_failed'))
    ) THEN
        RAISE EXCEPTION 'invalid third-party consent transition % -> %',
            OLD.status, NEW.status USING ERRCODE = '23514';
    END IF;
    IF OLD.responded_at IS NOT NULL
       AND (NEW.responded_at IS DISTINCT FROM OLD.responded_at
            OR NEW.responded_by_principal_id IS DISTINCT FROM OLD.responded_by_principal_id)
    THEN
        RAISE EXCEPTION 'a recorded holder answer is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
ALTER FUNCTION request_engine.guard_third_party_consent_transition()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.guard_third_party_consent_transition() FROM PUBLIC;
CREATE TRIGGER third_party_consent_requests_guard_transition
    BEFORE DELETE OR UPDATE ON request_engine.third_party_consent_requests
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_third_party_consent_transition();
CREATE TRIGGER third_party_consent_requests_revision_step
    BEFORE UPDATE ON request_engine.third_party_consent_requests
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_exact_revision_step();
CREATE TRIGGER third_party_consent_requests_touch
    BEFORE UPDATE ON request_engine.third_party_consent_requests
    FOR EACH ROW EXECUTE FUNCTION request_engine.touch_updated_at();
REVOKE ALL ON TABLE request_engine.third_party_consent_requests FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.third_party_consent_requests
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.third_party_consent_requests TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_TABLE)
    op.execute(
        f"""
ALTER TABLE request_engine.organization_channel_policies
    DROP CONSTRAINT organization_channel_policies_purpose_check,
    ADD CONSTRAINT organization_channel_policies_purpose_check CHECK (
        purpose = ANY (ARRAY[{_PURPOSES}, 'third_party_consent'::text])
    );
"""
    )


def downgrade() -> None:
    raise RuntimeError("third-party consent requests are history; roll forward")
