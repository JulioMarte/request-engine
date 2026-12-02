"""Self-service passkeys: several devices, names, relying party per credential (ADR 0025).

Owner request (2026-11-13): sign in and approve with the fingerprint, the face or the
phone's PIN/pattern, and keep several passkeys (one per phone, computer or security key)
in one account, listing, renaming and removing them without help.

* ``webauthn_credentials.rp_id`` (nullable, forward-only): the relying party the
  credential was registered for. Rows created before this migration stay NULL — the
  migration cannot know which RP a deployment served — and the Python layer reads NULL as
  the deployment's default RP (``localhost`` on the dev stack). Every new registration
  through ``finalize_webauthn_registration`` records it. Credentials promoted by the
  installation claim keep NULL (default RP); documented limitation.
* ``webauthn_credentials.friendly_name`` (nullable, 1..64 trimmed chars, no control
  characters): a label such as "Android · Chrome", editable by its owner.
* ``webauthn_credential_facts``: append-only provenance (registered / renamed / revoked,
  acting session). Private global table; definer functions only.
* ``request_auth.finalize_webauthn_registration`` gains ``p_rp_id`` and
  ``p_friendly_name`` (defaults NULL; the old 9-argument signature is dropped). EXECUTE
  grants made outside migrations are captured and re-applied across the drop.
* ``request_auth.read_webauthn_credentials`` also returns ``rp_id`` (return type change
  => drop/create, grants carried over).
* ``request_auth.read_own_webauthn_credentials(session)``,
  ``request_auth.rename_own_webauthn_credential(session, credential, name)`` and
  ``request_auth.revoke_own_webauthn_credential(session, credential)``: the session is the
  only selector (no identity argument). Rename and revoke require that session's last
  credential proof to be at most five minutes old and not recovery-derived
  (``reauthentication_required``) — Python checks the same first. Revoke refuses the last
  active passkey of an identity without an active password (``last_credential``).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (native identity credentials).
* Guarantees: new INV-WEBAUTHN-SELF-SERVICE-001; INV-WEBAUTHN-ORIGIN-RP-001 strengthened
  (allow-lists only carry credentials of the ceremony's RP).
* Change class: CONTROLLED additive (nullable columns with CHECKs valid for existing rows,
  new private table, new functions, two signature/return-type changes with ACL
  carry-over). No backfill.
* Locks: canonical authority (SHARE) -> identity -> credential -> session. Revoke takes the
  identity FOR UPDATE, which registration also takes FOR UPDATE: two concurrent revokes of
  the last two passkeys, or a revoke racing a registration, serialize on the identity row,
  so the last-credential count is never decided on a stale snapshot. Rename takes the
  identity FOR SHARE and the credential FOR UPDATE.
* Sessions on revoke: every active session that signed in with that credential, plus every
  other session of the identity proven by a passkey through step-up (whose credential is
  not recorded); the acting session survives unless it signed in with that credential.
* Roll-forward only.
* Falsification: tests/db/test_webauthn_self_service.py,
  tests/e2e/test_native_passkey_self_service_http.py.
"""

from alembic import op

revision: str = "0048_passkey_self_service"
down_revision: str | None = "0047_platform_action_proofs"
branch_labels: str | None = None
depends_on: str | None = None

_FINALIZE_OLD = (
    "request_auth.finalize_webauthn_registration("
    "bytea, uuid, bytea, bytea, bigint, text, boolean, boolean, boolean)"
)
_FINALIZE_NEW = (
    "request_auth.finalize_webauthn_registration("
    "bytea, uuid, bytea, bytea, bigint, text, boolean, boolean, boolean, text, text)"
)
_READ = "request_auth.read_webauthn_credentials(uuid)"
_READ_OWN = "request_auth.read_own_webauthn_credentials(uuid)"
_RENAME = "request_auth.rename_own_webauthn_credential(uuid, uuid, text)"
_REVOKE = "request_auth.revoke_own_webauthn_credential(uuid, uuid)"

_SCHEMA = r"""
ALTER TABLE request_engine.webauthn_credentials
    ADD COLUMN rp_id text,
    ADD COLUMN friendly_name text,
    ADD CONSTRAINT webauthn_credentials_rp_id_check CHECK (
        rp_id IS NULL
        OR (char_length(rp_id) BETWEEN 1 AND 253 AND rp_id ~ '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$')
    ),
    ADD CONSTRAINT webauthn_credentials_friendly_name_check CHECK (
        friendly_name IS NULL
        OR (
            char_length(friendly_name) BETWEEN 1 AND 64
            AND friendly_name = btrim(friendly_name)
            AND friendly_name !~ '[[:cntrl:]]'
        )
    );

CREATE TABLE request_engine.webauthn_credential_facts (
    id uuid DEFAULT gen_random_uuid() NOT NULL PRIMARY KEY,
    native_identity_id uuid NOT NULL
        REFERENCES request_engine.native_identities(id),
    webauthn_credential_id uuid NOT NULL
        REFERENCES request_engine.webauthn_credentials(id),
    event_kind text NOT NULL,
    session_id uuid,
    friendly_name text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT webauthn_credential_facts_kind_check
        CHECK (event_kind = ANY (ARRAY['registered'::text, 'renamed'::text, 'revoked'::text])),
    CONSTRAINT webauthn_credential_facts_session_check
        CHECK (event_kind = 'registered' OR session_id IS NOT NULL)
);
CREATE INDEX webauthn_credential_facts_identity_idx
    ON request_engine.webauthn_credential_facts (native_identity_id, created_at);
CREATE TRIGGER webauthn_credential_facts_append_only
    BEFORE DELETE OR UPDATE ON request_engine.webauthn_credential_facts
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_immutable_mutation();
ALTER TABLE request_engine.webauthn_credential_facts OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.webauthn_credential_facts FROM PUBLIC;
"""

_CAPTURE_AND_DROP = rf"""
-- Carry EXECUTE grants made outside migrations (deployment logins) across the drop.
CREATE TEMPORARY TABLE re_0048_function_grants ON COMMIT DROP AS
SELECT CASE WHEN p.oid = '{_FINALIZE_OLD}'::regprocedure THEN 'finalize' ELSE 'read' END
           AS function_key,
       pg_get_userbyid(acl.grantee) AS grantee
  FROM pg_proc AS p, aclexplode(p.proacl) AS acl
 WHERE p.oid IN ('{_FINALIZE_OLD}'::regprocedure, '{_READ}'::regprocedure)
   AND acl.privilege_type = 'EXECUTE' AND acl.grantee <> 0 AND acl.grantee <> p.proowner;

DROP FUNCTION {_FINALIZE_OLD};
DROP FUNCTION {_READ};
"""

_FINALIZE = r"""
CREATE FUNCTION request_auth.finalize_webauthn_registration(
    p_challenge_digest bytea, p_credential_row_id uuid, p_credential_id_bytes bytea,
    p_public_key bytea, p_sign_count bigint, p_aaguid text, p_backup_eligible boolean,
    p_backup_state boolean, p_user_verified boolean,
    p_rp_id text DEFAULT NULL, p_friendly_name text DEFAULT NULL)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_challenge request_engine.webauthn_challenges%ROWTYPE;
    v_identity_status text;
BEGIN
    IF p_challenge_digest IS NULL
       OR octet_length(p_challenge_digest) <> 32
       OR p_credential_row_id IS NULL
       OR p_credential_id_bytes IS NULL
       OR octet_length(p_credential_id_bytes) NOT BETWEEN 16 AND 1023
       OR p_public_key IS NULL
       OR octet_length(p_public_key) = 0
       OR p_sign_count < 0
       OR p_aaguid IS NULL
       OR p_aaguid !~ '^[0-9a-f]{32}$'
       OR (p_rp_id IS NOT NULL AND (char_length(p_rp_id) NOT BETWEEN 1 AND 253
           OR p_rp_id !~ '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$'))
       OR (p_friendly_name IS NOT NULL AND (char_length(p_friendly_name) NOT BETWEEN 1 AND 64
           OR p_friendly_name <> btrim(p_friendly_name)
           OR p_friendly_name ~ '[[:cntrl:]]'))
    THEN
        RETURN false;
    END IF;

    SELECT challenge.* INTO v_challenge
      FROM request_engine.webauthn_challenges AS challenge
     WHERE challenge.challenge_digest = p_challenge_digest
       AND challenge.purpose = 'registration'
       AND challenge.status = 'pending'
       AND challenge.expires_at > clock_timestamp()
     FOR UPDATE;
    IF NOT FOUND OR v_challenge.native_identity_id IS NULL
       OR v_challenge.user_handle IS NULL THEN
        RETURN false;
    END IF;

    -- A suspended native authority must not accept new credentials.
    PERFORM 1
      FROM request_engine.identity_authorities AS authority
      JOIN request_engine.native_identities AS native_identity
        ON native_identity.identity_authority_id = authority.id
     WHERE native_identity.id = v_challenge.native_identity_id
       AND authority.kind = 'native' AND authority.status = 'active'
     FOR SHARE OF authority;
    IF NOT FOUND THEN RETURN false; END IF;

    SELECT identity.status INTO v_identity_status
      FROM request_engine.native_identities AS identity
     WHERE identity.id = v_challenge.native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_identity_status <> 'active' THEN
        RETURN false;
    END IF;

    IF v_challenge.expires_at <= clock_timestamp() THEN RETURN false; END IF;

    BEGIN
    INSERT INTO request_engine.webauthn_credentials (
        id, native_identity_id, credential_id, public_key, sign_count,
        aaguid, backup_eligible, backup_state, user_verified, user_handle,
        rp_id, friendly_name
    ) VALUES (
        p_credential_row_id, v_challenge.native_identity_id,
        p_credential_id_bytes, p_public_key, p_sign_count, p_aaguid,
        p_backup_eligible, p_backup_state, p_user_verified, v_challenge.user_handle,
        p_rp_id, p_friendly_name
    )
    ON CONFLICT (credential_id) DO NOTHING;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    IF v_challenge.expires_at <= clock_timestamp() THEN
        RAISE EXCEPTION 'WebAuthn finalization deadline elapsed' USING ERRCODE = 'PWE01';
    END IF;

    INSERT INTO request_engine.webauthn_credential_facts (
        native_identity_id, webauthn_credential_id, event_kind, friendly_name)
    VALUES (v_challenge.native_identity_id, p_credential_row_id, 'registered', p_friendly_name);

    UPDATE request_engine.webauthn_challenges
       SET status = 'consumed', consumed_at = clock_timestamp()
     WHERE id = v_challenge.id;
    RETURN true;
    EXCEPTION WHEN SQLSTATE 'PWE01' THEN
        RETURN false;
    END;
END
$$;

CREATE FUNCTION request_auth.read_webauthn_credentials(p_native_identity_id uuid)
    RETURNS TABLE(id uuid, credential_id bytea, public_key bytea, sign_count bigint,
                  aaguid text, backup_eligible boolean, backup_state boolean,
                  user_verified boolean, status text, rp_id text)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
    SELECT credential.id, credential.credential_id, credential.public_key,
           credential.sign_count, credential.aaguid, credential.backup_eligible,
           credential.backup_state, credential.user_verified, credential.status,
           credential.rp_id
      FROM request_engine.webauthn_credentials AS credential
     WHERE credential.native_identity_id = p_native_identity_id
$$;
"""

# The bearer session is the only selector; it must be live under a live identity/authority.
_LIVE_SESSION = r"""
    SELECT s.native_identity_id, s.webauthn_credential_id,
           (s.last_authenticated_at >= clock_timestamp() - interval '5 minutes'
            AND NOT s.recovery_derived)
      INTO v_identity, v_session_credential, v_fresh
      FROM request_engine.native_sessions AS s
      JOIN request_engine.native_identities AS i ON i.id = s.native_identity_id
      JOIN request_engine.identity_authorities AS a ON a.id = i.identity_authority_id
     WHERE s.id = p_session_id AND s.status = 'active' AND s.expires_at > clock_timestamp()
       AND s.session_epoch = i.session_epoch AND i.status = 'active'
       AND a.kind = 'native' AND a.status = 'active';
"""

_SELF_SERVICE = rf"""
CREATE FUNCTION request_auth.read_own_webauthn_credentials(p_session_id uuid)
    RETURNS TABLE(id uuid, friendly_name text, rp_id text, created_at timestamp with time zone,
                  last_used_at timestamp with time zone, backup_eligible boolean,
                  backup_state boolean, signed_in_with boolean, revocable boolean)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_identity uuid;
    v_session_credential uuid;
    v_fresh boolean;
    v_has_password boolean;
    v_active bigint;
BEGIN
    IF p_session_id IS NULL THEN RETURN; END IF;
{_LIVE_SESSION}
    IF v_identity IS NULL THEN RETURN; END IF;
    SELECT EXISTS (
        SELECT 1 FROM request_engine.native_credentials AS c
         WHERE c.native_identity_id = v_identity AND c.status = 'active')
      INTO v_has_password;
    SELECT count(*) INTO v_active
      FROM request_engine.webauthn_credentials AS c
     WHERE c.native_identity_id = v_identity AND c.status = 'active';
    RETURN QUERY
    SELECT c.id, c.friendly_name, c.rp_id, c.created_at, c.last_used_at,
           c.backup_eligible, c.backup_state,
           (c.id IS NOT DISTINCT FROM v_session_credential),
           (v_has_password OR v_active > 1)
      FROM request_engine.webauthn_credentials AS c
     WHERE c.native_identity_id = v_identity AND c.status = 'active'
     ORDER BY c.created_at, c.id;
END
$$;

CREATE FUNCTION request_auth.rename_own_webauthn_credential(
    p_session_id uuid, p_credential_row_id uuid, p_friendly_name text)
    RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_identity uuid;
    v_session_credential uuid;
    v_fresh boolean;
BEGIN
    IF p_session_id IS NULL OR p_credential_row_id IS NULL THEN RETURN 'not_found'; END IF;
    IF p_friendly_name IS NULL OR char_length(p_friendly_name) NOT BETWEEN 1 AND 64
       OR p_friendly_name <> btrim(p_friendly_name) OR p_friendly_name ~ '[[:cntrl:]]'
    THEN
        RETURN 'invalid_name';
    END IF;
{_LIVE_SESSION}
    IF v_identity IS NULL THEN RETURN 'session_invalid'; END IF;
    IF NOT v_fresh THEN RETURN 'reauthentication_required'; END IF;

    -- Canonical lock order: authority -> identity -> credential -> session.
    PERFORM 1
      FROM request_engine.identity_authorities AS a
      JOIN request_engine.native_identities AS i ON i.identity_authority_id = a.id
     WHERE i.id = v_identity AND a.kind = 'native' AND a.status = 'active'
     FOR SHARE OF a;
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;
    PERFORM 1 FROM request_engine.native_identities AS i
     WHERE i.id = v_identity AND i.status = 'active' FOR SHARE;
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;
    PERFORM 1 FROM request_engine.webauthn_credentials AS c
     WHERE c.id = p_credential_row_id AND c.native_identity_id = v_identity
       AND c.status = 'active'
     FOR UPDATE;
    IF NOT FOUND THEN RETURN 'not_found'; END IF;
    PERFORM 1 FROM request_engine.native_sessions AS s
     WHERE s.id = p_session_id AND s.native_identity_id = v_identity AND s.status = 'active'
       AND s.expires_at > clock_timestamp()
     FOR SHARE;
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;

    UPDATE request_engine.webauthn_credentials
       SET friendly_name = p_friendly_name, revision = revision + 1
     WHERE id = p_credential_row_id;
    INSERT INTO request_engine.webauthn_credential_facts (
        native_identity_id, webauthn_credential_id, event_kind, session_id, friendly_name)
    VALUES (v_identity, p_credential_row_id, 'renamed', p_session_id, p_friendly_name);
    RETURN 'renamed';
END
$$;

CREATE FUNCTION request_auth.revoke_own_webauthn_credential(
    p_session_id uuid, p_credential_row_id uuid)
    RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_identity uuid;
    v_session_credential uuid;
    v_fresh boolean;
    v_others bigint;
    v_has_password boolean;
BEGIN
    IF p_session_id IS NULL OR p_credential_row_id IS NULL THEN RETURN 'not_found'; END IF;
{_LIVE_SESSION}
    IF v_identity IS NULL THEN RETURN 'session_invalid'; END IF;
    IF NOT v_fresh THEN RETURN 'reauthentication_required'; END IF;

    -- Canonical lock order: authority -> identity -> credential -> session. The identity
    -- row (FOR UPDATE, as registration takes it) serializes the last-credential decision.
    PERFORM 1
      FROM request_engine.identity_authorities AS a
      JOIN request_engine.native_identities AS i ON i.identity_authority_id = a.id
     WHERE i.id = v_identity AND a.kind = 'native' AND a.status = 'active'
     FOR SHARE OF a;
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;
    PERFORM 1 FROM request_engine.native_identities AS i
     WHERE i.id = v_identity AND i.status = 'active' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;
    PERFORM 1 FROM request_engine.webauthn_credentials AS c
     WHERE c.id = p_credential_row_id AND c.native_identity_id = v_identity
       AND c.status = 'active'
     FOR UPDATE;
    IF NOT FOUND THEN RETURN 'not_found'; END IF;
    PERFORM 1 FROM request_engine.native_sessions AS s
     WHERE s.id = p_session_id AND s.native_identity_id = v_identity AND s.status = 'active'
       AND s.expires_at > clock_timestamp()
     FOR SHARE;
    -- Re-read under the identity lock: a concurrent revoke may have ended this session.
    IF NOT FOUND THEN RETURN 'session_invalid'; END IF;

    SELECT count(*) INTO v_others
      FROM request_engine.webauthn_credentials AS c
     WHERE c.native_identity_id = v_identity AND c.status = 'active'
       AND c.id <> p_credential_row_id;
    SELECT EXISTS (
        SELECT 1 FROM request_engine.native_credentials AS c
         WHERE c.native_identity_id = v_identity AND c.status = 'active')
      INTO v_has_password;
    IF v_others = 0 AND NOT v_has_password THEN
        RETURN 'last_credential';
    END IF;

    UPDATE request_engine.webauthn_credentials
       SET status = 'revoked', revision = revision + 1, revoked_at = clock_timestamp()
     WHERE id = p_credential_row_id;
    -- Sessions that signed in with this passkey, and other sessions proven by a passkey
    -- through step-up (that credential is not recorded), lose their authority. The acting
    -- session survives unless it signed in with this passkey.
    UPDATE request_engine.native_sessions
       SET status = 'revoked', revoked_at = clock_timestamp(),
           revocation_reason = 'webauthn_credential_revoked'
     WHERE status = 'active'
       AND (
           webauthn_credential_id = p_credential_row_id
           OR (
               native_identity_id = v_identity
               AND webauthn_credential_id IS NULL
               AND 'webauthn' = ANY(authentication_methods)
               AND id <> p_session_id
           )
       );
    INSERT INTO request_engine.webauthn_credential_facts (
        native_identity_id, webauthn_credential_id, event_kind, session_id)
    VALUES (v_identity, p_credential_row_id, 'revoked', p_session_id);
    IF v_session_credential IS NOT DISTINCT FROM p_credential_row_id THEN
        RETURN 'revoked_signed_out';
    END IF;
    RETURN 'revoked';
END
$$;
"""

_ACL = rf"""
ALTER FUNCTION {_FINALIZE_NEW} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_READ} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_READ_OWN} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_RENAME} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_REVOKE} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {_FINALIZE_NEW} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_READ} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_READ_OWN} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_RENAME} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_REVOKE} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {_FINALIZE_NEW} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_READ} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_READ_OWN} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_RENAME} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_REVOKE} TO request_engine_app;
DO $grants$
DECLARE
    v_grant record;
BEGIN
    FOR v_grant IN SELECT function_key, grantee FROM re_0048_function_grants LOOP
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION %s TO %I',
            CASE WHEN v_grant.function_key = 'finalize' THEN '{_FINALIZE_NEW}' ELSE '{_READ}' END,
            v_grant.grantee);
    END LOOP;
END
$grants$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (_SCHEMA, _CAPTURE_AND_DROP, _FINALIZE, _SELF_SERVICE, _ACL):
        bind.exec_driver_sql(statement.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0048_passkey_self_service is roll-forward only")
