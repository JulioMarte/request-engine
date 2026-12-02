"""Party relationships, client-to-client representation and contact possession (F1).

Product need (``request-engine-app/docs/planes/identidad-terceros-y-contactos.md``,
phase F1): a client may act for another person (a spouse, the parent of a minor),
the same person may write from another number, and a family may share one number.
Until now the WhatsApp agent booked with ``appointments.subject_override`` (audited
as staff) and every contact point was stored ``verified = true``, which only means
"an operator entered it". This migration adds the structural truth the engine
needs to let a *proven* holder act, without letting a phone number alone grant
authority.

Change (expand-only):

* ``party_contact_points`` gains ``role`` (``primary``/``alternate``),
  ``belongs_to_party_id`` (the number on this Party's record belongs to another
  Party, e.g. the mother's phone on the child's record) and a possession state
  kept apart from ``verified``: ``possession_verified_at``, ``possession_method``
  (``staff_attested`` today), ``possession_verified_by_principal_id`` and
  ``possession_provenance``. Existing rows start ``primary``, unowned and
  **unverified for possession** (conservative: a subject- or operator-entered
  number on a shared family phone proves nothing about who holds it).
* new ``party_relationships`` (Party <-> Party: partner, guardian, child,
  caregiver, emergency_contact) with source, validity and revocation. A
  relationship is informative only; nothing reads it as authority.
* new ``party_representations`` (client -> client): a representative Party may act
  for a represented Party with one exact scope (``appointments.book`` or
  ``appointments.manage``), a mandatory validity end, who granted it and why.
* new ``request_engine.lock_inbound_contact_party_authority`` (S4): resolves the
  authority a channel-attested inbound contact carries over a subject Party inside
  the caller's transaction.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (Party registry and Party authority). Booking consumes
  the authority function inside its own transactions, exactly as it already
  consumes ``lock_current_party_authority``.
* Guarantees: INV-AUTHORITY-001, INV-TENANT-001, INV-PROVENANCE-001 and the new
  INV-CONTACT-POSSESSION-001, INV-PARTY-REPRESENTATION-001 and
  INV-PARTY-RELATIONSHIP-001.
* Change class: CONTROLLED additive. New columns have safe defaults; new tables,
  function, trigger and indexes only. No backfill grants authority.
* Structural backstops:
  - contact role CHECK; ``belongs_to_party_id`` composite tenant FK and "not the
    same Party" CHECK;
  - possession columns all-or-none; possession only on an active contact point
    that belongs to its own Party (``belongs_to_party_id IS NULL``);
  - partial unique index: one possession-verified contact point per
    ``(organization, channel, value)``. A number proven to be one person's own
    number cannot be anyone else's own number, so S4 resolution is never
    ambiguous;
  - BEFORE UPDATE trigger: deactivating a contact point withdraws possession;
  - relationships/representations: tenant composite FKs, self-link CHECKs,
    closed vocabularies, partial unique "one active row per link", mandatory
    representation expiry no further than 19 years after ``valid_from`` (a
    guardianship never becomes perpetual), and guard triggers that allow only
    the active -> revoked transition (all other columns immutable, no DELETE).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: Python commands validate and acquire
  idempotency; the authority function locks ``FOR SHARE`` the attested contact
  point, its Party, the representation row and the subject Party. Writers that
  can withdraw this authority (possession withdrawal, contact deactivation,
  representation revocation, Party deactivation) each take ``FOR UPDATE`` on one
  of those rows, so a withdrawal serializes with an in-flight admitted command and
  denies the next one; it never retroactively cancels a committed one.
* Tenant/RLS/roles: both tables owned by ``request_engine_schema_owner``,
  ENABLE + FORCE RLS with the standard ``current_organization_id()`` policy.
  ``request_engine_app``: SELECT, INSERT, UPDATE (UPDATE is constrained by the
  guard triggers to revocation); ``request_engine_admin``: ALL. The function is
  SECURITY INVOKER, so the caller's RLS applies, and is granted to app/admin only.
* Failure/concurrency: duplicate active link -> 23505 (typed conflict);
  concurrent possession claims on one number -> exactly one winner (23505).
* Roll-forward only: downgrade refused (authority provenance is history).
* Falsification: tests/db/test_party_third_party_authority.py and
  tests/e2e/test_third_party_authority_http.py.
"""

from alembic import op

revision: str = "0009_party_third_party_authority"
down_revision: str | None = "0008_location_directions"
branch_labels: str | None = None
depends_on: str | None = None

_CONTACT_POINTS = """
ALTER TABLE request_engine.party_contact_points
    ADD COLUMN role text DEFAULT 'primary' NOT NULL,
    ADD COLUMN belongs_to_party_id uuid,
    ADD COLUMN possession_verified_at timestamp with time zone,
    ADD COLUMN possession_method text,
    ADD COLUMN possession_verified_by_principal_id uuid,
    ADD COLUMN possession_provenance text,
    ADD CONSTRAINT party_contact_points_role_check
        CHECK (role IN ('primary', 'alternate')),
    ADD CONSTRAINT party_contact_points_belongs_to_other_check
        CHECK (belongs_to_party_id IS NULL OR belongs_to_party_id <> party_id),
    ADD CONSTRAINT party_contact_points_belongs_to_party_fkey
        FOREIGN KEY (organization_id, belongs_to_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    ADD CONSTRAINT party_contact_points_possession_verifier_fkey
        FOREIGN KEY (organization_id, possession_verified_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    ADD CONSTRAINT party_contact_points_possession_method_check
        CHECK (possession_method IS NULL OR possession_method IN ('staff_attested')),
    ADD CONSTRAINT party_contact_points_possession_shape_check CHECK (
        (possession_verified_at IS NULL) = (possession_method IS NULL)
        AND (possession_verified_at IS NULL) = (possession_verified_by_principal_id IS NULL)
        AND (possession_verified_at IS NULL) = (possession_provenance IS NULL)
        AND (possession_provenance IS NULL
             OR length(btrim(possession_provenance)) BETWEEN 1 AND 500)
    ),
    ADD CONSTRAINT party_contact_points_possession_own_active_check CHECK (
        possession_verified_at IS NULL OR (active AND belongs_to_party_id IS NULL)
    );

CREATE UNIQUE INDEX party_contact_points_possession_holder_uq
    ON request_engine.party_contact_points
    USING btree (organization_id, channel, normalized_value)
    WHERE possession_verified_at IS NOT NULL;

CREATE FUNCTION request_engine.withdraw_contact_possession_on_deactivate()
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
    END IF;
    RETURN NEW;
END
$$;
ALTER FUNCTION request_engine.withdraw_contact_possession_on_deactivate()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.withdraw_contact_possession_on_deactivate() FROM PUBLIC;
CREATE TRIGGER party_contact_points_possession_on_deactivate
    BEFORE UPDATE ON request_engine.party_contact_points
    FOR EACH ROW EXECUTE FUNCTION request_engine.withdraw_contact_possession_on_deactivate();
"""

_RELATIONSHIPS = """
CREATE TABLE request_engine.party_relationships (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    party_id uuid NOT NULL,
    related_party_id uuid NOT NULL,
    kind text NOT NULL,
    source text NOT NULL,
    provenance_reference text NOT NULL,
    recorded_by_principal_id uuid NOT NULL,
    status text DEFAULT 'active' NOT NULL,
    valid_from timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    valid_until timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by_principal_id uuid,
    revocation_reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT party_relationships_pkey PRIMARY KEY (id),
    CONSTRAINT party_relationships_organization_id_id_key UNIQUE (organization_id, id),
    CONSTRAINT party_relationships_distinct_check CHECK (party_id <> related_party_id),
    CONSTRAINT party_relationships_kind_check CHECK (
        kind IN ('partner', 'guardian', 'child', 'caregiver', 'emergency_contact')
    ),
    CONSTRAINT party_relationships_source_check
        CHECK (source IN ('holder_declared', 'staff_verified_document')),
    CONSTRAINT party_relationships_provenance_check
        CHECK (length(btrim(provenance_reference)) BETWEEN 1 AND 500),
    CONSTRAINT party_relationships_status_check CHECK (status IN ('active', 'revoked')),
    CONSTRAINT party_relationships_validity_check
        CHECK (valid_until IS NULL OR valid_until > valid_from),
    CONSTRAINT party_relationships_revocation_check CHECK (
        (status = 'revoked') = (revoked_at IS NOT NULL)
        AND (revoked_at IS NULL) = (revoked_by_principal_id IS NULL)
        AND (revocation_reason IS NULL OR length(btrim(revocation_reason)) BETWEEN 1 AND 500)
    ),
    CONSTRAINT party_relationships_party_fkey FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT party_relationships_related_party_fkey
        FOREIGN KEY (organization_id, related_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT party_relationships_recorded_by_fkey
        FOREIGN KEY (organization_id, recorded_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT party_relationships_revoked_by_fkey
        FOREIGN KEY (organization_id, revoked_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
ALTER TABLE request_engine.party_relationships OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.party_relationships ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.party_relationships FORCE ROW LEVEL SECURITY;
CREATE POLICY party_relationships_tenant_policy ON request_engine.party_relationships
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE UNIQUE INDEX party_relationships_active_link_uq
    ON request_engine.party_relationships
    USING btree (organization_id, party_id, related_party_id, kind)
    WHERE status = 'active';
CREATE INDEX party_relationships_related_idx
    ON request_engine.party_relationships
    USING btree (organization_id, related_party_id, created_at, id);

CREATE FUNCTION request_engine.guard_party_link_revocation() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
DECLARE
    v_old jsonb;
    v_new jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '% rows are history; revoke instead of deleting', TG_TABLE_NAME
            USING ERRCODE = '23514';
    END IF;
    IF OLD.status <> 'active' OR NEW.status <> 'revoked' THEN
        RAISE EXCEPTION '% rows only move from active to revoked', TG_TABLE_NAME
            USING ERRCODE = '23514';
    END IF;
    v_old := to_jsonb(OLD) - ARRAY['status', 'revoked_at', 'revoked_by_principal_id',
                                   'revocation_reason', 'revision', 'updated_at'];
    v_new := to_jsonb(NEW) - ARRAY['status', 'revoked_at', 'revoked_by_principal_id',
                                   'revocation_reason', 'revision', 'updated_at'];
    IF v_old IS DISTINCT FROM v_new THEN
        RAISE EXCEPTION '% grant facts are immutable', TG_TABLE_NAME
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
ALTER FUNCTION request_engine.guard_party_link_revocation() OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.guard_party_link_revocation() FROM PUBLIC;
CREATE TRIGGER party_relationships_guard_revocation
    BEFORE DELETE OR UPDATE ON request_engine.party_relationships
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_party_link_revocation();
REVOKE ALL ON TABLE request_engine.party_relationships FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.party_relationships TO request_engine_app;
GRANT ALL ON TABLE request_engine.party_relationships TO request_engine_admin;
"""

_REPRESENTATIONS = """
CREATE TABLE request_engine.party_representations (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    representative_party_id uuid NOT NULL,
    represented_party_id uuid NOT NULL,
    scope_key text NOT NULL,
    authority_kind text NOT NULL,
    grant_source text NOT NULL,
    granted_by_principal_id uuid NOT NULL,
    provenance_reference text NOT NULL,
    relationship_id uuid,
    status text DEFAULT 'active' NOT NULL,
    valid_from timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    valid_until timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    revoked_by_principal_id uuid,
    revocation_reason text,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT party_representations_pkey PRIMARY KEY (id),
    CONSTRAINT party_representations_organization_id_id_key UNIQUE (organization_id, id),
    CONSTRAINT party_representations_distinct_check
        CHECK (representative_party_id <> represented_party_id),
    CONSTRAINT party_representations_scope_check
        CHECK (scope_key IN ('appointments.book', 'appointments.manage')),
    CONSTRAINT party_representations_authority_kind_check
        CHECK (authority_kind IN ('guardian', 'authorized_contact')),
    CONSTRAINT party_representations_grant_source_check
        CHECK (grant_source IN ('staff_verified_document', 'holder_in_person')),
    CONSTRAINT party_representations_provenance_check
        CHECK (length(btrim(provenance_reference)) BETWEEN 1 AND 500),
    CONSTRAINT party_representations_status_check CHECK (status IN ('active', 'revoked')),
    CONSTRAINT party_representations_validity_check CHECK (
        valid_until > valid_from AND valid_until <= valid_from + interval '19 years'
    ),
    CONSTRAINT party_representations_revision_check CHECK (revision > 0),
    CONSTRAINT party_representations_revocation_check CHECK (
        (status = 'revoked') = (revoked_at IS NOT NULL)
        AND (revoked_at IS NULL) = (revoked_by_principal_id IS NULL)
        AND (revocation_reason IS NULL OR length(btrim(revocation_reason)) BETWEEN 1 AND 500)
    ),
    CONSTRAINT party_representations_representative_fkey
        FOREIGN KEY (organization_id, representative_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT party_representations_represented_fkey
        FOREIGN KEY (organization_id, represented_party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT party_representations_granted_by_fkey
        FOREIGN KEY (organization_id, granted_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT party_representations_revoked_by_fkey
        FOREIGN KEY (organization_id, revoked_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT party_representations_relationship_fkey
        FOREIGN KEY (organization_id, relationship_id)
        REFERENCES request_engine.party_relationships (organization_id, id)
);
ALTER TABLE request_engine.party_representations OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.party_representations ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.party_representations FORCE ROW LEVEL SECURITY;
CREATE POLICY party_representations_tenant_policy ON request_engine.party_representations
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE UNIQUE INDEX party_representations_active_scope_uq
    ON request_engine.party_representations
    USING btree (organization_id, representative_party_id, represented_party_id, scope_key)
    WHERE status = 'active';
CREATE INDEX party_representations_represented_idx
    ON request_engine.party_representations
    USING btree (organization_id, represented_party_id, created_at, id);
CREATE TRIGGER party_representations_guard_revocation
    BEFORE DELETE OR UPDATE ON request_engine.party_representations
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_party_link_revocation();
CREATE TRIGGER party_representations_revision_step
    BEFORE UPDATE ON request_engine.party_representations
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_exact_revision_step();
CREATE TRIGGER party_representations_touch
    BEFORE UPDATE ON request_engine.party_representations
    FOR EACH ROW EXECUTE FUNCTION request_engine.touch_updated_at();
REVOKE ALL ON TABLE request_engine.party_representations FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.party_representations
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.party_representations TO request_engine_admin;
"""

_AUTHORITY_FUNCTION = """
CREATE FUNCTION request_engine.lock_inbound_contact_party_authority(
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
-- possession-verified contact point that belongs to its own active Party.
-- Holder: that Party is the subject (scope limited to appointment scopes).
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
ALTER FUNCTION request_engine.lock_inbound_contact_party_authority(
    uuid, text, text, uuid, text
) OWNER TO request_engine_schema_owner;
"""


def upgrade() -> None:
    op.execute(_CONTACT_POINTS)
    op.execute(_RELATIONSHIPS)
    op.execute(_REPRESENTATIONS)
    op.execute(_AUTHORITY_FUNCTION)
    op.execute(
        """
REVOKE ALL ON FUNCTION request_engine.lock_inbound_contact_party_authority(
    uuid, text, text, uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.lock_inbound_contact_party_authority(
    uuid, text, text, uuid, text) TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.lock_inbound_contact_party_authority(
    uuid, text, text, uuid, text) TO request_engine_admin;
"""
    )


def downgrade() -> None:
    raise RuntimeError("party authority provenance is history; roll forward")
