"""Patient-owned platform profile (T2) and one-time intake links for cédula and insurance (T3).

Owner decisions (2026-11-10, ``request-engine-app/docs/planes/
datos-entre-clinicas-terceros-avisos-y-agente-de-equipo.md`` §0, §2, §7.1, §7.2):

* **T2.** Patient data passes between clinics only with the patient's «sí» (Ley 172-13
  art. 5.4, 27, 28: consent before giving data to another controller; knowing that someone
  is a patient of clinic X is health data, art. 6.10). S0d identity exchange is reused, not
  duplicated: the patient's platform profile is a ``portable_party_identities`` row whose
  alias is the patient's own WhatsApp number (``portable_party_identifiers`` kind
  ``whatsapp``, authority ``channel``, keyed HMAC fingerprint, never the raw number), the
  local link is ``organization_party_bindings`` with the new proof
  ``subject_channel_consent`` (the subject consents from their own number, attested by the
  channel adapter), next to ``operator_document_witness``. The profile itself
  (``portable_party_subject_profiles``) holds only the display name the patient consented to
  and timestamps: no phone (the number is the key and the destination receives it from the
  attested sender), no birth date (Party has none), nothing clinical, and **no clinic**
  (unlike the publisher-scoped S0d snapshots). A profile not re-attested for 180 days is
  not reusable (recycled numbers, as E5). Revocation clears the name and stops every future
  reuse. Each consent (save, reuse, revoke) is a tenant-scoped immutable fact
  (``subject_identity_consents``: date, exact text shown, message id, number) of the clinic
  where it was given.
* **T3.** Cédula and insurance never go through WhatsApp chat (WhatsApp Business policy
  forbids collecting full ID numbers): a single-use, expiring link to a platform form.
  ``party_intake_links`` stores only the SHA-256 of the token (256-bit secret), the Party,
  the requested fields, at most 72 hours of validity, a counter of rejected submissions
  (10 locks the link) and the outcome. The token carries the organization id so the public
  form resolves the tenant without any cross-tenant read; values are written to the
  clinic's Party (identity document, insurance identifier), never to the link row.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: Tenancy (S0d identity exchange, Party registry).
* Guarantees: INV-IDENTITY-EXCHANGE (S0d proof obligations: keyed fingerprints only, no
  source tenant ever revealed, runtime roles cannot read global portable tables),
  INV-TENANT-001, INV-AUTHORITY-001, INV-PROVENANCE-001; new INV-SUBJECT-PROFILE-001 and
  INV-PARTY-INTAKE-LINK-001.
* Change class: CONTROLLED additive. S0d CHECKs widen to admit the channel alias and the
  subject proof; the S0d operator functions keep refusing them
  (``identity_exchange_identifier_valid_v1`` is unchanged).
* READ/PLAN/LOCK/VALIDATE/WRITE/EMIT: the subject definer functions take the same S0d
  advisory locks (fingerprint, then organization + portable Party) before reading or writing
  global rows; the intake link row is locked FOR UPDATE before the Party writes.
* Tenant/RLS/roles: the global profile table has no runtime privilege (definer functions
  only, EXECUTE to ``request_engine_app``); both tenant tables ENABLE + FORCE RLS with the
  standard policy; consents are SELECT/INSERT only for the app (immutable by privilege);
  intake links SELECT/INSERT/UPDATE with a transition guard trigger.
* Roll-forward only.
* Falsification: tests/e2e/test_subject_platform_profile_http.py,
  tests/e2e/test_party_intake_links_http.py.
"""

from alembic import op

revision: str = "0021_subject_profiles_intake"
down_revision: str | None = "0020_possession_hardening"
branch_labels: str | None = None
depends_on: str | None = None

_S0D_WIDEN = """
ALTER TABLE request_engine.portable_party_identifiers
    DROP CONSTRAINT portable_party_identifier_authority_ck,
    ADD CONSTRAINT portable_party_identifier_authority_ck CHECK (
        (kind = 'cedula' AND authority = 'DO:JCE')
        OR (kind = 'passport' AND authority ~ '^[A-Z]{2}$')
        OR (kind = 'rnc' AND authority = 'DO:DGII')
        OR (kind = 'whatsapp' AND authority = 'channel')
    ),
    DROP CONSTRAINT portable_party_identifier_subject_ck,
    ADD CONSTRAINT portable_party_identifier_subject_ck CHECK (
        (party_kind = 'person' AND kind IN ('cedula', 'passport', 'whatsapp'))
        OR (party_kind = 'organization' AND kind = 'rnc')
    ),
    DROP CONSTRAINT portable_party_identifiers_kind_check,
    ADD CONSTRAINT portable_party_identifiers_kind_check
        CHECK (kind IN ('cedula', 'passport', 'rnc', 'whatsapp'));

ALTER TABLE request_engine.organization_party_bindings
    DROP CONSTRAINT organization_party_bindings_proof_kind_check,
    ADD CONSTRAINT organization_party_bindings_proof_kind_check
        CHECK (proof_kind IN ('operator_document_witness', 'subject_channel_consent'));
"""

_PROFILE = """
CREATE TABLE request_engine.portable_party_subject_profiles (
    portable_party_id uuid NOT NULL,
    display_name text,
    consented_at timestamp with time zone,
    last_attested_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT portable_party_subject_profiles_pkey PRIMARY KEY (portable_party_id),
    CONSTRAINT portable_party_subject_profiles_identity_fkey
        FOREIGN KEY (portable_party_id)
        REFERENCES request_engine.portable_party_identities (id),
    CONSTRAINT portable_party_subject_profiles_state_check CHECK (
        (revoked_at IS NULL) = (display_name IS NOT NULL)
        AND (revoked_at IS NULL) = (consented_at IS NOT NULL)
    ),
    CONSTRAINT portable_party_subject_profiles_name_check CHECK (
        display_name IS NULL
        OR (display_name = btrim(display_name) AND char_length(display_name) BETWEEN 1 AND 200)
    ),
    CONSTRAINT portable_party_subject_profiles_revision_check CHECK (revision > 0)
);
ALTER TABLE request_engine.portable_party_subject_profiles
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.portable_party_subject_profiles FROM PUBLIC;
GRANT ALL ON TABLE request_engine.portable_party_subject_profiles TO request_engine_admin;
"""

_CONSENTS = """
CREATE TABLE request_engine.subject_identity_consents (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    party_id uuid,
    kind text NOT NULL,
    proof_kind text DEFAULT 'subject_channel_consent' NOT NULL,
    contact_channel text NOT NULL,
    contact_value text NOT NULL,
    consent_text text NOT NULL,
    consent_message_id text,
    consented_at timestamp with time zone NOT NULL,
    recorded_by_principal_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT subject_identity_consents_pkey PRIMARY KEY (id),
    CONSTRAINT subject_identity_consents_organization_id_id_key UNIQUE (organization_id, id),
    CONSTRAINT subject_identity_consents_kind_check
        CHECK (kind IN ('profile_save', 'profile_reuse', 'profile_revoke')),
    CONSTRAINT subject_identity_consents_proof_check
        CHECK (proof_kind = 'subject_channel_consent'),
    CONSTRAINT subject_identity_consents_channel_check CHECK (contact_channel = 'whatsapp'),
    CONSTRAINT subject_identity_consents_text_check
        CHECK (char_length(btrim(consent_text)) BETWEEN 1 AND 2000),
    CONSTRAINT subject_identity_consents_message_check CHECK (
        consent_message_id IS NULL OR char_length(consent_message_id) BETWEEN 1 AND 200
    ),
    CONSTRAINT subject_identity_consents_party_check
        CHECK (party_id IS NOT NULL OR kind = 'profile_revoke'),
    CONSTRAINT subject_identity_consents_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT subject_identity_consents_recorded_by_fkey
        FOREIGN KEY (organization_id, recorded_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id)
);
ALTER TABLE request_engine.subject_identity_consents OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.subject_identity_consents ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.subject_identity_consents FORCE ROW LEVEL SECURITY;
CREATE POLICY subject_identity_consents_tenant_policy
    ON request_engine.subject_identity_consents
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
CREATE INDEX subject_identity_consents_party_idx
    ON request_engine.subject_identity_consents
    USING btree (organization_id, party_id, consented_at DESC);
REVOKE ALL ON TABLE request_engine.subject_identity_consents FROM PUBLIC;
-- Immutable by privilege: the runtime may record a consent and read it, never change it.
GRANT SELECT, INSERT ON TABLE request_engine.subject_identity_consents
    TO request_engine_app;
GRANT ALL ON TABLE request_engine.subject_identity_consents TO request_engine_admin;
"""

_INTAKE = """
CREATE TABLE request_engine.party_intake_links (
    id uuid DEFAULT uuidv7() NOT NULL,
    organization_id uuid NOT NULL,
    party_id uuid NOT NULL,
    token_hash text NOT NULL,
    fields text[] NOT NULL,
    reservation_id uuid,
    status text DEFAULT 'open' NOT NULL,
    failed_attempts integer DEFAULT 0 NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    issued_by_principal_id uuid NOT NULL,
    issued_contact_point_id uuid,
    submitted_at timestamp with time zone,
    outcome text,
    submitted_fields text[],
    review_reasons text[],
    revision bigint DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT party_intake_links_pkey PRIMARY KEY (id),
    CONSTRAINT party_intake_links_organization_id_id_key UNIQUE (organization_id, id),
    CONSTRAINT party_intake_links_token_hash_key UNIQUE (token_hash),
    CONSTRAINT party_intake_links_token_hash_check CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT party_intake_links_fields_check CHECK (
        cardinality(fields) BETWEEN 1 AND 2
        AND fields <@ ARRAY['cedula', 'insurance']::text[]
    ),
    CONSTRAINT party_intake_links_status_check
        CHECK (status IN ('open', 'submitted', 'superseded', 'locked')),
    CONSTRAINT party_intake_links_attempts_check CHECK (failed_attempts BETWEEN 0 AND 10),
    CONSTRAINT party_intake_links_expiry_check CHECK (
        expires_at > created_at AND expires_at <= created_at + interval '72 hours'
    ),
    CONSTRAINT party_intake_links_outcome_check CHECK (
        (status = 'submitted') = (submitted_at IS NOT NULL)
        AND (status = 'submitted') = (outcome IS NOT NULL)
        AND (status = 'submitted') = (submitted_fields IS NOT NULL)
        AND (outcome IS NULL OR outcome IN ('stored', 'needs_review'))
        AND (review_reasons IS NULL OR outcome = 'needs_review')
    ),
    CONSTRAINT party_intake_links_submitted_fields_check CHECK (
        submitted_fields IS NULL
        OR submitted_fields <@ ARRAY['cedula', 'insurance', 'no_insurance']::text[]
    ),
    CONSTRAINT party_intake_links_revision_check CHECK (revision > 0),
    CONSTRAINT party_intake_links_party_fkey
        FOREIGN KEY (organization_id, party_id)
        REFERENCES request_engine.parties (organization_id, id),
    CONSTRAINT party_intake_links_reservation_fkey
        FOREIGN KEY (organization_id, reservation_id)
        REFERENCES request_engine.reservations (organization_id, id),
    CONSTRAINT party_intake_links_issued_by_fkey
        FOREIGN KEY (organization_id, issued_by_principal_id)
        REFERENCES request_engine.principals (organization_id, id),
    CONSTRAINT party_intake_links_contact_fkey
        FOREIGN KEY (organization_id, issued_contact_point_id)
        REFERENCES request_engine.party_contact_points (organization_id, id)
);
ALTER TABLE request_engine.party_intake_links OWNER TO request_engine_schema_owner;
ALTER TABLE request_engine.party_intake_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE ONLY request_engine.party_intake_links FORCE ROW LEVEL SECURITY;
CREATE POLICY party_intake_links_tenant_policy
    ON request_engine.party_intake_links
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
-- One open link per Party: issuing a new one supersedes the previous in the same command.
CREATE UNIQUE INDEX party_intake_links_open_party_uq
    ON request_engine.party_intake_links USING btree (organization_id, party_id)
    WHERE status = 'open';
CREATE INDEX party_intake_links_party_idx
    ON request_engine.party_intake_links USING btree (organization_id, party_id, created_at DESC);

CREATE FUNCTION request_engine.guard_party_intake_link_transition()
    RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
DECLARE
    v_mutable text[] := ARRAY['status', 'failed_attempts', 'submitted_at', 'outcome',
                              'submitted_fields', 'review_reasons', 'revision', 'updated_at'];
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'intake links are history' USING ERRCODE = '23514';
    END IF;
    IF (to_jsonb(OLD) - v_mutable) IS DISTINCT FROM (to_jsonb(NEW) - v_mutable) THEN
        RAISE EXCEPTION 'intake link facts are immutable' USING ERRCODE = '23514';
    END IF;
    IF OLD.status <> 'open' THEN
        RAISE EXCEPTION 'a closed intake link never changes' USING ERRCODE = '23514';
    END IF;
    IF NEW.failed_attempts < OLD.failed_attempts THEN
        RAISE EXCEPTION 'intake link attempts only grow' USING ERRCODE = '23514';
    END IF;
    IF NEW.status = 'open' AND (NEW.submitted_at IS NOT NULL OR NEW.outcome IS NOT NULL) THEN
        RAISE EXCEPTION 'an open intake link has no outcome' USING ERRCODE = '23514';
    END IF;
    NEW.revision := OLD.revision + 1;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END
$$;
ALTER FUNCTION request_engine.guard_party_intake_link_transition()
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.guard_party_intake_link_transition() FROM PUBLIC;
CREATE TRIGGER party_intake_links_guard
    BEFORE UPDATE OR DELETE ON request_engine.party_intake_links
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_party_intake_link_transition();

REVOKE ALL ON TABLE request_engine.party_intake_links FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON TABLE request_engine.party_intake_links TO request_engine_app;
GRANT ALL ON TABLE request_engine.party_intake_links TO request_engine_admin;
"""

# The narrow S0d-style bridge for the subject's own platform profile. Every function checks
# the trusted actor context (organization + authenticated principal) exactly like the S0d
# operator functions, takes the same advisory locks and never returns another tenant's
# identifiers. The HMAC key stays in the application (S0d §5): PostgreSQL verifies that the
# local Party currently holds an own WhatsApp contact point, not the fingerprint itself.
_FUNCTIONS = """
CREATE FUNCTION request_engine.subject_profile_actor_v1(p_principal_id uuid)
    RETURNS uuid
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := nullif(current_setting('request_engine.organization_id', true), '')::uuid;
    v_actor uuid := nullif(
        current_setting('request_engine.authenticated_principal_id', true), '')::uuid;
BEGIN
    IF v_org IS NULL OR v_actor IS NULL OR v_actor <> p_principal_id THEN
        RAISE EXCEPTION 'subject profile actor context mismatch' USING ERRCODE = '42501';
    END IF;
    RETURN v_org;
END
$$;
ALTER FUNCTION request_engine.subject_profile_actor_v1(uuid)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_engine.subject_profile_actor_v1(uuid) FROM PUBLIC;

-- (fresh profile exists, this organization already bound to it). A profile is fresh when
-- active, not revoked and re-attested within 180 days.
CREATE FUNCTION request_engine.subject_profile_status_v1(
    p_fingerprint text, p_principal_id uuid
) RETURNS TABLE(profile_fresh boolean, bound_here boolean)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := request_engine.subject_profile_actor_v1(p_principal_id);
    v_identity uuid;
BEGIN
    IF p_fingerprint !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid subject fingerprint' USING ERRCODE = '22023';
    END IF;
    SELECT i.portable_party_id INTO v_identity
    FROM request_engine.portable_party_identifiers i
    JOIN request_engine.portable_party_identities p ON p.id = i.portable_party_id AND p.active
    WHERE i.kind = 'whatsapp' AND i.authority = 'channel' AND i.fingerprint = p_fingerprint
      AND i.active;
    RETURN QUERY SELECT
        EXISTS (SELECT 1 FROM request_engine.portable_party_subject_profiles s
                WHERE s.portable_party_id = v_identity AND s.revoked_at IS NULL
                  AND s.last_attested_at > clock_timestamp() - interval '180 days'),
        EXISTS (SELECT 1 FROM request_engine.organization_party_bindings b
                WHERE b.organization_id = v_org AND b.portable_party_id = v_identity
                  AND b.active);
END
$$;
ALTER FUNCTION request_engine.subject_profile_status_v1(text, uuid)
    OWNER TO request_engine_schema_owner;

-- The subject saves (or refreshes) their own profile from this clinic's Party, which must
-- currently hold an own WhatsApp contact point. Reuses an S0d identity the Party is already
-- bound to (the number becomes one more alias); refuses to join two identities.
CREATE FUNCTION request_engine.save_subject_profile_v1(
    p_party_id uuid, p_fingerprint text, p_principal_id uuid
) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := request_engine.subject_profile_actor_v1(p_principal_id);
    v_name text;
    v_bound uuid;
    v_alias uuid;
    v_identity uuid;
BEGIN
    IF p_fingerprint !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid subject fingerprint' USING ERRCODE = '22023';
    END IF;
    SELECT p.display_name INTO v_name
    FROM request_engine.parties p
    WHERE p.organization_id = v_org AND p.id = p_party_id AND p.active
      AND p.party_kind = 'person'
      AND EXISTS (
          SELECT 1 FROM request_engine.party_contact_points cp
          WHERE cp.organization_id = p.organization_id AND cp.party_id = p.id
            AND cp.channel = 'whatsapp' AND cp.active AND cp.belongs_to_party_id IS NULL
            AND cp.possession_verified_at IS NOT NULL
            AND request_engine.contact_possession_is_current(
                    cp.possession_method, cp.possession_last_attested_at))
    FOR SHARE OF p;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'the Party must hold its own WhatsApp number' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'person:whatsapp:channel:' || p_fingerprint, 0));
    PERFORM pg_advisory_xact_lock(hashtextextended(v_org::text || ':' || p_party_id::text, 0));
    SELECT b.portable_party_id INTO v_bound
    FROM request_engine.organization_party_bindings b
    WHERE b.organization_id = v_org AND b.party_id = p_party_id AND b.active FOR UPDATE;
    SELECT i.portable_party_id INTO v_alias
    FROM request_engine.portable_party_identifiers i
    JOIN request_engine.portable_party_identities p ON p.id = i.portable_party_id AND p.active
    WHERE i.kind = 'whatsapp' AND i.authority = 'channel' AND i.fingerprint = p_fingerprint
      AND i.active FOR UPDATE OF i;
    IF v_bound IS NOT NULL AND v_alias IS NOT NULL AND v_bound <> v_alias THEN
        RAISE EXCEPTION 'number would join two portable identities' USING ERRCODE = '23505';
    END IF;
    v_identity := coalesce(v_bound, v_alias);
    IF v_identity IS NULL THEN
        INSERT INTO request_engine.portable_party_identities(party_kind)
        VALUES ('person') RETURNING id INTO v_identity;
    ELSIF NOT EXISTS (SELECT 1 FROM request_engine.portable_party_identities p
                      WHERE p.id = v_identity AND p.party_kind = 'person' AND p.active) THEN
        RAISE EXCEPTION 'portable identity Party kind mismatch' USING ERRCODE = '23514';
    END IF;
    IF v_alias IS NULL THEN
        INSERT INTO request_engine.portable_party_identifiers(
            portable_party_id, party_kind, kind, authority, fingerprint)
        VALUES (v_identity, 'person', 'whatsapp', 'channel', p_fingerprint);
    END IF;
    INSERT INTO request_engine.portable_party_subject_profiles(
        portable_party_id, display_name, consented_at, last_attested_at)
    VALUES (v_identity, btrim(v_name), clock_timestamp(), clock_timestamp())
    ON CONFLICT (portable_party_id) DO UPDATE
    SET display_name = EXCLUDED.display_name, consented_at = EXCLUDED.consented_at,
        last_attested_at = EXCLUDED.last_attested_at, revoked_at = NULL,
        revision = request_engine.portable_party_subject_profiles.revision + 1,
        updated_at = clock_timestamp();
    IF v_bound IS NULL THEN
        IF EXISTS (SELECT 1 FROM request_engine.organization_party_bindings b
                   WHERE b.organization_id = v_org AND b.portable_party_id = v_identity
                     AND b.active AND b.party_id <> p_party_id) THEN
            RAISE EXCEPTION 'portable identity already belongs to another local Party'
                USING ERRCODE = '23505';
        END IF;
        INSERT INTO request_engine.organization_party_bindings(
            organization_id, party_id, portable_party_id, proof_kind,
            consented_fields, created_by_principal_id)
        VALUES (v_org, p_party_id, v_identity, 'subject_channel_consent',
                ARRAY['display_name', 'phone'], p_principal_id);
    END IF;
    RETURN v_identity;
END
$$;
ALTER FUNCTION request_engine.save_subject_profile_v1(uuid, text, uuid)
    OWNER TO request_engine_schema_owner;

-- Lock and read a reusable profile for this organization: fresh, not revoked, not bound
-- here yet. Returns nothing otherwise (callers answer one indistinguishable outcome).
CREATE FUNCTION request_engine.claim_subject_profile_v1(
    p_fingerprint text, p_principal_id uuid
) RETURNS TABLE(portable_party_id uuid, display_name text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := request_engine.subject_profile_actor_v1(p_principal_id);
    v_identity uuid;
BEGIN
    IF p_fingerprint !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid subject fingerprint' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'person:whatsapp:channel:' || p_fingerprint, 0));
    SELECT i.portable_party_id INTO v_identity
    FROM request_engine.portable_party_identifiers i
    JOIN request_engine.portable_party_identities p ON p.id = i.portable_party_id AND p.active
    WHERE i.kind = 'whatsapp' AND i.authority = 'channel' AND i.fingerprint = p_fingerprint
      AND i.active;
    IF v_identity IS NULL THEN RETURN; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(v_org::text || ':' || v_identity::text, 0));
    IF EXISTS (SELECT 1 FROM request_engine.organization_party_bindings b
               WHERE b.organization_id = v_org AND b.portable_party_id = v_identity
                 AND b.active) THEN
        RETURN;
    END IF;
    RETURN QUERY
    UPDATE request_engine.portable_party_subject_profiles s
       SET last_attested_at = clock_timestamp(), revision = s.revision + 1,
           updated_at = clock_timestamp()
     WHERE s.portable_party_id = v_identity AND s.revoked_at IS NULL
       AND s.last_attested_at > clock_timestamp() - interval '180 days'
    RETURNING s.portable_party_id, s.display_name;
END
$$;
ALTER FUNCTION request_engine.claim_subject_profile_v1(text, uuid)
    OWNER TO request_engine_schema_owner;

-- Bind a Party this organization just created from a claimed profile (same transaction).
CREATE FUNCTION request_engine.bind_subject_profile_v1(
    p_portable_party_id uuid, p_party_id uuid, p_principal_id uuid
) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := request_engine.subject_profile_actor_v1(p_principal_id);
    v_binding uuid;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM request_engine.parties p
        WHERE p.organization_id = v_org AND p.id = p_party_id AND p.active
          AND p.party_kind = 'person') THEN
        RAISE EXCEPTION 'active local person Party required' USING ERRCODE = '22023';
    END IF;
    INSERT INTO request_engine.organization_party_bindings(
        organization_id, party_id, portable_party_id, proof_kind,
        consented_fields, created_by_principal_id)
    VALUES (v_org, p_party_id, p_portable_party_id, 'subject_channel_consent',
            ARRAY['display_name', 'phone'], p_principal_id)
    RETURNING id INTO v_binding;
    RETURN v_binding;
END
$$;
ALTER FUNCTION request_engine.bind_subject_profile_v1(uuid, uuid, uuid)
    OWNER TO request_engine_schema_owner;

-- «No compartan mis datos»: clears the name and stops every future reuse. Silent: the
-- same (void) outcome whether or not a profile existed.
CREATE FUNCTION request_engine.revoke_subject_profile_v1(
    p_fingerprint text, p_principal_id uuid
) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $$
DECLARE
    v_org uuid := request_engine.subject_profile_actor_v1(p_principal_id);
BEGIN
    IF v_org IS NULL OR p_fingerprint !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid subject fingerprint' USING ERRCODE = '22023';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(
        'person:whatsapp:channel:' || p_fingerprint, 0));
    UPDATE request_engine.portable_party_subject_profiles s
       SET display_name = NULL, consented_at = NULL, revoked_at = clock_timestamp(),
           revision = s.revision + 1, updated_at = clock_timestamp()
      FROM request_engine.portable_party_identifiers i
     WHERE i.portable_party_id = s.portable_party_id AND i.kind = 'whatsapp'
       AND i.authority = 'channel' AND i.fingerprint = p_fingerprint AND i.active
       AND s.revoked_at IS NULL;
END
$$;
ALTER FUNCTION request_engine.revoke_subject_profile_v1(text, uuid)
    OWNER TO request_engine_schema_owner;
"""

_GRANTS = """
REVOKE ALL ON FUNCTION request_engine.subject_profile_status_v1(text, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_engine.save_subject_profile_v1(uuid, text, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_engine.claim_subject_profile_v1(text, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_engine.bind_subject_profile_v1(uuid, uuid, uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_engine.revoke_subject_profile_v1(text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_engine.subject_profile_status_v1(text, uuid)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.save_subject_profile_v1(uuid, text, uuid)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.claim_subject_profile_v1(text, uuid)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.bind_subject_profile_v1(uuid, uuid, uuid)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_engine.revoke_subject_profile_v1(text, uuid)
    TO request_engine_app;
"""


def upgrade() -> None:
    op.execute(_S0D_WIDEN)
    op.execute(_PROFILE)
    op.execute(_CONSENTS)
    op.execute(_INTAKE)
    op.execute(_FUNCTIONS)
    op.execute(_GRANTS)


def downgrade() -> None:
    raise RuntimeError("identity consent and intake provenance is history; roll forward")
