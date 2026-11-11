"""Security: a number registered for somebody else never becomes their own (review of T0+T1).

Independent review of slice T0+T1 (2026-11-10), findings 1, 2, 3, 5 and 6:

1. **HIGH.** ``attest_inbound_contact_possession`` records channel possession when exactly
   one active Party lists the number as its own. The WhatsApp assistant registers a family
   member («para mi hija Ana») with the *sender's* number, so an unregistered mother became
   the possessor of Ana's record: holder authority over Ana (her appointments, cancel/move
   staff bookings, grant representations as Ana). Fixed at the data level so it survives
   later messages: ``party_contact_points.listed_for_another`` marks a number saved on a
   Party for contact purposes although it belongs to somebody else (the person who wrote,
   or reception's «número de otra persona»). Such a row is never an attestation candidate
   and can never carry possession (CHECK), while ``listed_contact`` (book only) still
   matches it. When the mother later registers herself, her own row is the single eligible
   candidate and becomes the possessor. Staff verification of possession clears the mark.
2. **HIGH (pre-existing).** Withdrawing possession cleared every possession column, which
   erased the lapsed marker that keeps a recycled number from attaching to anybody; the
   next message from the new owner got possession. ``possession_blocked_at`` is now set by
   the withdrawal: while an active row of the value carries it and nobody possesses the
   value, channel attestation records nothing and the value books for nobody
   (``request_engine.contact_value_untrusted``), until staff verify a row.
3. **MEDIUM.** ``party_representations.representative_given_name``: the name the holder gave
   for the person they authorized. The holder's own list shows that name, never the
   clinic's record of whoever holds that number.

Findings 5 (one instant for ``valid_from``/``valid_until``) and 6 (an expired authorization
blocked re-authorizing) are Python changes in ``holder_representations.py``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (contact possession, Party Representations).
* Guarantees: INV-CHANNEL-POSSESSION-001 and INV-CONTACT-POSSESSION-001 (amended: listed for
  another, withdrawal blocks), INV-RESERVATION-BOOKED-BY-001 (a withdrawn number books for
  nobody), INV-PARTY-REPRESENTATION-001 (given name), INV-AUTHORITY-001.
* Change class: CONTROLLED additive. Defaults keep every existing row valid
  (``listed_for_another = false``, no block, no given name). No backfill: rows already
  attested wrongly before this fix are not guessed at (pre-production dev data only); staff
  withdraw them, which now blocks the value.
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT of attestation unchanged: the possessing row (or the
  single candidate row) is locked FOR UPDATE; the new block test reads rows of the same
  value under the caller's RLS before the candidate count.
* Tenant/RLS/roles: no new table or role; ``contact_value_untrusted`` is SECURITY INVOKER,
  EXECUTE to ``request_engine_app`` and ``request_engine_admin`` only.
* Roll-forward only.
* Falsification: tests/e2e/test_contact_possession_hardening_http.py.
"""

from alembic import op

revision: str = "0020_possession_hardening"
down_revision: str | None = "0019_tenant_controller_v12"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = """
ALTER TABLE request_engine.party_contact_points
    ADD COLUMN listed_for_another boolean DEFAULT false NOT NULL,
    ADD COLUMN possession_blocked_at timestamp with time zone,
    ADD CONSTRAINT party_contact_points_listed_for_another_check CHECK (
        NOT listed_for_another OR possession_verified_at IS NULL
    ),
    ADD CONSTRAINT party_contact_points_possession_blocked_check CHECK (
        possession_blocked_at IS NULL OR possession_verified_at IS NULL
    );

ALTER TABLE request_engine.party_representations
    ADD COLUMN representative_given_name text,
    ADD CONSTRAINT party_representations_given_name_check CHECK (
        representative_given_name IS NULL
        OR (representative_given_name = btrim(representative_given_name)
            AND char_length(representative_given_name) BETWEEN 1 AND 200)
    );
"""

_UNTRUSTED = """
CREATE FUNCTION request_engine.contact_value_untrusted(
    p_organization_id uuid,
    p_channel text,
    p_normalized_value text
) RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path TO 'pg_catalog', 'request_engine'
    AS $$
-- A number nobody may be presumed to hold: a channel possession that lapsed after 180
-- days of silence (possibly recycled), or staff withdrew a possession and nobody was
-- verified since. Such a value attests nobody and books for nobody (E5, T0 listed_contact).
SELECT EXISTS (
    SELECT 1
    FROM request_engine.party_contact_points cp
    WHERE cp.organization_id = p_organization_id
      AND cp.channel = p_channel
      AND cp.normalized_value = p_normalized_value
      AND (
          (cp.possession_verified_at IS NOT NULL
           AND NOT request_engine.contact_possession_is_current(
                   cp.possession_method, cp.possession_last_attested_at))
          OR (cp.possession_blocked_at IS NOT NULL AND cp.active
              AND NOT EXISTS (
                  SELECT 1
                  FROM request_engine.party_contact_points held
                  WHERE held.organization_id = cp.organization_id
                    AND held.channel = cp.channel
                    AND held.normalized_value = cp.normalized_value
                    AND held.possession_verified_at IS NOT NULL))
      )
)
$$;
ALTER FUNCTION request_engine.contact_value_untrusted(uuid, text, text)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.contact_value_untrusted(uuid, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.contact_value_untrusted(uuid, text, text)
    TO request_engine_app, request_engine_admin;

CREATE OR REPLACE FUNCTION request_engine.attest_inbound_contact_possession(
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
-- left untouched. A value whose possession staff withdrew attests nobody until staff
-- verify again. Otherwise channel possession is recorded only when exactly one active
-- Party lists the number as its own active contact point (a number saved for somebody
-- else, listed_for_another, is never a candidate: migration 0020).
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
    IF request_engine.contact_value_untrusted(
           p_organization_id, p_channel, p_normalized_value) THEN
        RETURN NULL;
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
       AND NOT cp.listed_for_another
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
       AND possession_blocked_at IS NULL
       AND active
       AND belongs_to_party_id IS NULL
       AND NOT listed_for_another
    RETURNING id INTO v_id;
    RETURN v_id;
END
$$;
"""


def upgrade() -> None:
    op.execute(_SCHEMA)
    op.execute(_UNTRUSTED)


def downgrade() -> None:
    raise RuntimeError("contact possession provenance is history; roll forward")
