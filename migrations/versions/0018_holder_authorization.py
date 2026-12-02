"""Holder-granted authorization and staff follow-up of unanswered third-party requests.

Owner decisions (2026-11-10, ``request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`` §3): the authority over an
appointment belongs to the patient. Another adult (spouse, adult child, caregiver) acts
only with the holder's authorization given **from the holder's own number** (scope
book/change/cancel, at most 90 days, revocable), or by a per-change request to the holder
that expires (24 h or before the appointment) and then goes to staff.

Change (expand-only):

* ``party_representations.grant_source`` accepts ``holder_channel``: a client-to-client
  Representation the represented holder granted from their own possession-verified
  WhatsApp number (through the assistant, with the holder's explicit «sí»). Such a row is
  always ``authorized_contact`` and expires no later than 90 days after it starts
  (``party_representations_holder_channel_check``). Guardianship of a minor stays
  staff-only (``staff_verified_document``).
* ``third_party_consent_requests`` gains the staff follow-up of a request nobody answered:
  ``staff_reviewed_at``, ``staff_reviewed_by_principal_id``, ``staff_review_note`` (all or
  none, only on an ``expired`` request, recorded once). The transition guard allows exactly
  that ``expired -> expired`` review write; every other fact stays immutable.
* partial index ``third_party_consent_requests_unanswered_idx`` for the staff list of
  unanswered (expired or overdue pending) requests not yet reviewed.
* ``request_engine.party_holds_own_contact(org, party)``: one definition of "the patient
  can confirm for themselves" (a current possession-verified own contact point). Booking
  uses it to narrow E6: whoever booked manages that Reservation only while the patient
  cannot be reached on a number of their own; otherwise the booker only requests (E3)
  and the patient confirms (owner decision: the authority is the patient's).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (Party Representations), Requests (third-party consent).
* Guarantees: INV-PARTY-REPRESENTATION-001 (amended: holder_channel source, 90-day bound),
  INV-THIRD-PARTY-CONSENT-001 (amended: expiry at the appointment start, staff review),
  INV-AUTHORITY-001, INV-TENANT-001, INV-PROVENANCE-001.
* Change class: CONTROLLED additive. Existing rows are valid under the new CHECKs (no
  holder_channel rows, no review columns yet); no backfill grants authority.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: holder grants lock the holder's possessing contact
  point and both Parties ``FOR SHARE`` before inserting (same order as staff grants); the
  staff review locks the request row ``FOR UPDATE``.
* Tenant/RLS/roles: no new table or role; existing RLS and grants apply.
* Roll-forward only.
* Falsification: tests/db/test_holder_authorization.py and
  tests/e2e/test_holder_authorization_http.py.
"""

from alembic import op

revision: str = "0018_holder_authorization"
down_revision: str | None = "0017_tenant_controller_v11"
branch_labels: str | None = None
depends_on: str | None = None

_REPRESENTATIONS = """
ALTER TABLE request_engine.party_representations
    DROP CONSTRAINT party_representations_grant_source_check,
    ADD CONSTRAINT party_representations_grant_source_check CHECK (
        grant_source IN ('staff_verified_document', 'holder_in_person', 'holder_channel')
    ),
    ADD CONSTRAINT party_representations_holder_channel_check CHECK (
        grant_source <> 'holder_channel'
        OR (authority_kind = 'authorized_contact'
            AND valid_until <= valid_from + interval '90 days')
    );
"""

_CONSENT = """
ALTER TABLE request_engine.third_party_consent_requests
    ADD COLUMN staff_reviewed_at timestamp with time zone,
    ADD COLUMN staff_reviewed_by_principal_id uuid,
    ADD COLUMN staff_review_note text,
    ADD CONSTRAINT third_party_consent_requests_staff_reviewer_fkey
        FOREIGN KEY (organization_id, staff_reviewed_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    ADD CONSTRAINT third_party_consent_requests_staff_review_check CHECK (
        (staff_reviewed_at IS NULL) = (staff_reviewed_by_principal_id IS NULL)
        AND (staff_reviewed_at IS NULL) = (staff_review_note IS NULL)
        AND (staff_review_note IS NULL
             OR (staff_review_note = btrim(staff_review_note)
                 AND char_length(staff_review_note) BETWEEN 1 AND 500))
        AND (staff_reviewed_at IS NULL OR status = 'expired')
    );

CREATE INDEX third_party_consent_requests_unanswered_idx
    ON request_engine.third_party_consent_requests
    USING btree (organization_id, expires_at, id)
    WHERE staff_reviewed_at IS NULL AND status IN ('pending', 'expired');

CREATE OR REPLACE FUNCTION request_engine.guard_third_party_consent_transition()
    RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
DECLARE
    v_mutable text[] := ARRAY['status', 'responded_at', 'responded_by_principal_id',
                              'outcome_code', 'outcome_reservation_revision',
                              'completed_at', 'revision', 'updated_at',
                              'staff_reviewed_at', 'staff_reviewed_by_principal_id',
                              'staff_review_note'];
    v_review text[] := ARRAY['staff_reviewed_at', 'staff_reviewed_by_principal_id',
                             'staff_review_note', 'revision', 'updated_at'];
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'third-party consent requests are history'
            USING ERRCODE = '23514';
    END IF;
    IF (to_jsonb(OLD) - v_mutable) IS DISTINCT FROM (to_jsonb(NEW) - v_mutable) THEN
        RAISE EXCEPTION 'third-party consent request facts are immutable'
            USING ERRCODE = '23514';
    END IF;
    -- Staff follow-up of an unanswered (expired) request: recorded once, nothing else moves.
    IF OLD.status = 'expired' AND NEW.status = 'expired' THEN
        IF OLD.staff_reviewed_at IS NOT NULL OR NEW.staff_reviewed_at IS NULL
           OR (to_jsonb(OLD) - v_review) IS DISTINCT FROM (to_jsonb(NEW) - v_review) THEN
            RAISE EXCEPTION 'an expired third-party consent request only records one staff review'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.staff_reviewed_at IS DISTINCT FROM OLD.staff_reviewed_at
       OR NEW.staff_reviewed_by_principal_id IS DISTINCT FROM OLD.staff_reviewed_by_principal_id
       OR NEW.staff_review_note IS DISTINCT FROM OLD.staff_review_note THEN
        RAISE EXCEPTION 'a staff review is only recorded on an expired request'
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
"""


_REACHABLE = """
CREATE FUNCTION request_engine.party_holds_own_contact(
    p_organization_id uuid,
    p_party_id uuid
) RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- The patient can confirm for themselves: they currently hold (possession-verified,
-- not lapsed) one of their own active contact points. While this is true, whoever booked
-- for them only *requests* changes (E6 booked-by no longer manages); see migration doc.
SELECT EXISTS (
    SELECT 1
    FROM request_engine.party_contact_points cp
    WHERE cp.organization_id = p_organization_id
      AND cp.party_id = p_party_id
      AND cp.possession_verified_at IS NOT NULL
      AND request_engine.contact_possession_is_current(
              cp.possession_method, cp.possession_last_attested_at)
      AND cp.active
      AND cp.belongs_to_party_id IS NULL
)
$$;
ALTER FUNCTION request_engine.party_holds_own_contact(uuid, uuid)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.party_holds_own_contact(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.party_holds_own_contact(uuid, uuid)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.party_holds_own_contact(uuid, uuid)
    TO request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_REPRESENTATIONS)
    op.execute(_CONSENT)
    op.execute(_REACHABLE)


def downgrade() -> None:
    raise RuntimeError("authority and consent provenance is history; roll forward")
