"""Holder secretary authority: channel-attested possession and booked-by (E5, E6).

Product need (``request-engine-agent/docs/diseno-secretaria-y-cotizaciones.md`` §1, owner
approved 2026-11-06): the WhatsApp assistant acts as the holder's secretary. An inbound
WhatsApp message proves control of that WhatsApp account (Meta verifies the number), so
asking every customer for a cédula would leave nobody with their own authority. Two
facts make that safe enough:

* **E5 — channel-attested possession.** A trusted channel adapter's attestation
  (``X-RE-Inbound-Contact``) on an appointment command or a Party registration marks the
  WhatsApp contact point as possessed *by the channel* (``possession_method =
  'channel_attested'``), but only when exactly one active Party lists that number as its
  own and nobody holds it yet. It is weaker than staff verification: it **lapses after
  180 days without an attested command** (recycled numbers), and a lapsed one is never
  refreshed or moved automatically; staff withdraw it or verify the number. Staff
  possession (``staff_attested``) never lapses. The single-holder index keeps a lapsed
  channel possession in place, so a recycled number cannot silently attach to a newly
  registered Party either.
* **E6 — booked by.** A Reservation created with an attested inbound contact records it
  (``booked_by_contact_channel``/``value``) and, when that number has a current possessor,
  ``booked_by_party_id``. The same attested contact has ``appointments.manage`` authority
  over that Reservation only (the mother who booked for her child can change it). The
  three columns are immutable after insert.

Change (expand-only):

* ``party_contact_points``: ``possession_method`` accepts ``channel_attested``; new
  ``possession_last_attested_at`` (required for, and only for, channel possession); the
  deactivation trigger also clears it.
* ``reservations``: ``booked_by_contact_channel``, ``booked_by_contact_value``,
  ``booked_by_party_id`` with pair/tenant FK CHECKs and an immutability trigger.
* ``request_engine.contact_possession_is_current(method, last_attested_at)``: one
  definition of "possession counts now".
* ``request_engine.lock_inbound_contact_party_authority``: replaced; a lapsed channel
  possession grants nothing.
* ``request_engine.attest_inbound_contact_possession(org, channel, value, principal)``:
  records/refreshes channel possession under the rules above, inside the caller's
  command transaction.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (possession, Party authority); Booking (Reservation booked-by).
* Guarantees: INV-CONTACT-POSSESSION-001 (amended), INV-AUTHORITY-001, INV-TENANT-001 and
  the new INV-CHANNEL-POSSESSION-001 and INV-RESERVATION-BOOKED-BY-001.
* Change class: CONTROLLED additive; existing rows unchanged (no channel possession and
  no booked-by contact exist yet).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: the attestation function locks the possessing row
  (or the single candidate row) FOR UPDATE before writing; it runs first in the Booking
  command transaction, before ``lock_inbound_contact_party_authority`` takes FOR SHARE on
  the same row (same transaction, no self-conflict) and before any Resource lock.
  Concurrent attestations of one number serialize on the row; a different Party racing
  for the same number loses on ``party_contact_points_possession_holder_uq``.
* Tenant/RLS/roles: SECURITY INVOKER functions under the caller's RLS; EXECUTE granted
  to ``request_engine_app`` and ``request_engine_admin`` only.
* Roll-forward only.
* Falsification: tests/db/test_holder_secretary_authority.py,
  tests/e2e/test_holder_secretary_http.py.
"""

from alembic import op

revision: str = "0011_holder_secretary_authority"
down_revision: str | None = "0010_third_party_consent"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
ALTER TABLE request_engine.party_contact_points
    DROP CONSTRAINT party_contact_points_possession_method_check,
    ADD CONSTRAINT party_contact_points_possession_method_check CHECK (
        possession_method IS NULL
        OR possession_method IN ('staff_attested', 'channel_attested')
    ),
    ADD COLUMN possession_last_attested_at timestamp with time zone,
    ADD CONSTRAINT party_contact_points_channel_possession_check CHECK (
        (possession_method = 'channel_attested') = (possession_last_attested_at IS NOT NULL)
        AND (possession_method IS DISTINCT FROM 'channel_attested' OR channel = 'whatsapp')
    );

CREATE OR REPLACE FUNCTION request_engine.withdraw_contact_possession_on_deactivate()
    RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
BEGIN
    IF NEW.active IS NOT TRUE THEN
        NEW.possession_verified_at := NULL;
        NEW.possession_method := NULL;
        NEW.possession_verified_by_principal_id := NULL;
        NEW.possession_provenance := NULL;
        NEW.possession_last_attested_at := NULL;
    END IF;
    RETURN NEW;
END
$$;

ALTER TABLE request_engine.reservations
    ADD COLUMN booked_by_contact_channel text,
    ADD COLUMN booked_by_contact_value text,
    ADD COLUMN booked_by_party_id uuid,
    ADD CONSTRAINT reservations_booked_by_contact_check CHECK (
        (booked_by_contact_channel IS NULL) = (booked_by_contact_value IS NULL)
        AND (booked_by_contact_channel IS NULL
             OR booked_by_contact_channel IN ('whatsapp', 'phone', 'email'))
        AND (booked_by_party_id IS NULL OR booked_by_contact_channel IS NOT NULL)
    ),
    ADD CONSTRAINT reservations_booked_by_party_fkey
        FOREIGN KEY (organization_id, booked_by_party_id)
        REFERENCES request_engine.parties (organization_id, id);
CREATE INDEX reservations_booked_by_contact_idx
    ON request_engine.reservations
    USING btree (organization_id, booked_by_contact_channel, booked_by_contact_value,
                 lower(during))
    WHERE booked_by_contact_channel IS NOT NULL;

CREATE FUNCTION request_engine.guard_reservation_booked_by() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
BEGIN
    IF NEW.booked_by_contact_channel IS DISTINCT FROM OLD.booked_by_contact_channel
       OR NEW.booked_by_contact_value IS DISTINCT FROM OLD.booked_by_contact_value
       OR NEW.booked_by_party_id IS DISTINCT FROM OLD.booked_by_party_id THEN
        RAISE EXCEPTION 'reservation booked-by provenance is immutable'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
ALTER FUNCTION request_engine.guard_reservation_booked_by() OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.guard_reservation_booked_by() FROM PUBLIC;
CREATE TRIGGER reservations_guard_booked_by
    BEFORE UPDATE ON request_engine.reservations
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_reservation_booked_by();

CREATE FUNCTION request_engine.contact_possession_is_current(
    p_method text,
    p_last_attested_at timestamp with time zone
) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT p_method = 'staff_attested'
        OR (p_method = 'channel_attested'
            AND p_last_attested_at > clock_timestamp() - interval '180 days')
$$;
ALTER FUNCTION request_engine.contact_possession_is_current(text, timestamp with time zone)
    OWNER TO request_engine_schema_owner;
"""

_AUTHORITY = """
CREATE OR REPLACE FUNCTION request_engine.lock_inbound_contact_party_authority(
    p_organization_id uuid,
    p_channel text,
    p_normalized_value text,
    p_subject_party_id uuid,
    p_scope_key text
) RETURNS TABLE(
    contact_point_id uuid,
    acting_party_id uuid,
    party_representation_id uuid,
    authority_kind text
)
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- S4: a channel-attested inbound contact is authority only through a current
-- possession of a contact point that belongs to its own active Party (staff possession,
-- or channel possession attested within 180 days). Holder: that Party is the subject.
-- Representative: that Party holds an active, currently valid, exact-scope
-- client-to-client Representation of the active subject. Never a chain.
BEGIN
    IF p_scope_key NOT IN ('appointments.book', 'appointments.manage') THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, NULL::uuid, 'self'::text
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties holder
            ON holder.organization_id = cp.organization_id
           AND holder.id = cp.party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND cp.party_id = p_subject_party_id
           AND holder.active
         FOR SHARE OF cp, holder;
    IF FOUND THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT cp.id, cp.party_id, pr.id, pr.authority_kind
          FROM request_engine.party_contact_points cp
          JOIN request_engine.parties representative
            ON representative.organization_id = cp.organization_id
           AND representative.id = cp.party_id
          JOIN request_engine.party_representations pr
            ON pr.organization_id = cp.organization_id
           AND pr.representative_party_id = cp.party_id
          JOIN request_engine.parties subject
            ON subject.organization_id = pr.organization_id
           AND subject.id = pr.represented_party_id
         WHERE cp.organization_id = p_organization_id
           AND cp.channel = p_channel
           AND cp.normalized_value = p_normalized_value
           AND cp.possession_verified_at IS NOT NULL
           AND request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at)
           AND cp.active
           AND cp.belongs_to_party_id IS NULL
           AND representative.active
           AND pr.represented_party_id = p_subject_party_id
           AND pr.scope_key = p_scope_key
           AND pr.status = 'active'
           AND pr.valid_from <= clock_timestamp()
           AND pr.valid_until > clock_timestamp()
           AND subject.active
         FOR SHARE OF cp, representative, pr, subject;
END
$$;

CREATE FUNCTION request_engine.attest_inbound_contact_possession(
    p_organization_id uuid,
    p_channel text,
    p_normalized_value text,
    p_principal_id uuid
) RETURNS uuid
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- E5: returns the contact point whose possession the attestation now supports, or
-- NULL. Only WhatsApp proves control of the number. An existing possession is never
-- moved: a current channel possession is refreshed, a lapsed one or a staff one is
-- left untouched. Otherwise channel possession is recorded only when exactly one
-- active Party lists the number as its own active contact point.
DECLARE
    v_id uuid;
    v_method text;
    v_last timestamp with time zone;
    v_candidates uuid[];
BEGIN
    IF p_channel <> 'whatsapp' THEN
        RETURN NULL;
    END IF;
    SELECT cp.id, cp.possession_method, cp.possession_last_attested_at
      INTO v_id, v_method, v_last
      FROM request_engine.party_contact_points cp
     WHERE cp.organization_id = p_organization_id
       AND cp.channel = p_channel
       AND cp.normalized_value = p_normalized_value
       AND cp.possession_verified_at IS NOT NULL
     FOR UPDATE OF cp;
    IF FOUND THEN
        IF v_method = 'channel_attested'
           AND request_engine.contact_possession_is_current(v_method, v_last) THEN
            UPDATE request_engine.party_contact_points
               SET possession_last_attested_at = clock_timestamp()
             WHERE organization_id = p_organization_id AND id = v_id;
            RETURN v_id;
        END IF;
        RETURN CASE WHEN v_method = 'staff_attested' THEN v_id END;
    END IF;
    SELECT array_agg(cp.id ORDER BY cp.id)
      INTO v_candidates
      FROM request_engine.party_contact_points cp
      JOIN request_engine.parties p
        ON p.organization_id = cp.organization_id AND p.id = cp.party_id
     WHERE cp.organization_id = p_organization_id
       AND cp.channel = p_channel
       AND cp.normalized_value = p_normalized_value
       AND cp.active
       AND cp.belongs_to_party_id IS NULL
       AND p.active;
    IF v_candidates IS NULL OR cardinality(v_candidates) <> 1 THEN
        RETURN NULL;
    END IF;
    UPDATE request_engine.party_contact_points
       SET possession_verified_at = clock_timestamp(),
           possession_method = 'channel_attested',
           possession_verified_by_principal_id = p_principal_id,
           possession_provenance = 'inbound WhatsApp message attested by the channel',
           possession_last_attested_at = clock_timestamp(),
           updated_at = clock_timestamp()
     WHERE organization_id = p_organization_id
       AND id = v_candidates[1]
       AND possession_verified_at IS NULL
       AND active
       AND belongs_to_party_id IS NULL
    RETURNING id INTO v_id;
    RETURN v_id;
END
$$;
ALTER FUNCTION request_engine.attest_inbound_contact_possession(uuid, text, text, uuid)
    OWNER TO request_engine_schema_owner;
"""

_GRANTS = """
REVOKE ALL ON FUNCTION request_engine.contact_possession_is_current(
    text, timestamp with time zone) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.contact_possession_is_current(
    text, timestamp with time zone) TO request_engine_app, request_engine_admin;
REVOKE ALL ON FUNCTION request_engine.attest_inbound_contact_possession(
    uuid, text, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.attest_inbound_contact_possession(
    uuid, text, text, uuid) TO request_engine_app, request_engine_admin;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)
    op.execute(_AUTHORITY)
    op.execute(_GRANTS)


def downgrade() -> None:
    raise RuntimeError("possession and booked-by provenance are history; roll forward")
