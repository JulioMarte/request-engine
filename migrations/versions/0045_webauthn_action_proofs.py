"""Action-bound passkey proofs for staff authority changes (ADR 0023).

Owner request (2026-11-13): the owner approves staff authority changes requested by chat
with a passkey on a web page. The passkey must sign the change itself, not only the
session, and the change must consume that approval atomically.

* ``webauthn_action_proofs``: one row per ceremony. The WebAuthn challenge is
  ``nonce || action_digest`` (only its SHA-256 is stored); the row binds native session,
  native identity, organization, principal, action kind and action digest. ``pending``
  (challenge issued, TTL <= 120 s) -> ``issued`` (assertion verified with user
  verification; only the SHA-256 of an opaque single-use proof is stored, TTL <= 120 s)
  -> ``consumed`` (inside the business command transaction). A newer ceremony for the
  same session expires the older pending one.
* ``request_auth.create_webauthn_action_challenge``: validates live session/identity and
  an active HUMAN tenant principal bound to that identity in that organization.
* ``request_auth.finalize_webauthn_action_proof``: same lock order and session/credential
  checks as ``finalize_webauthn_step_up``; also refreshes the session's authentication
  time and assurance exactly like step-up (a proof is a phishing-resistant re-auth).
* ``request_cmd.consume_webauthn_action_proof``: called by the owning command in its own
  transaction; matches organization / principal / native session from the trusted actor
  GUCs and the digest the command recomputed; row lock => one concurrent winner. SQLSTATE
  ``RAP01`` = invalid (unknown, used, expired, foreign), ``RAP02`` = action mismatch.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (WebAuthn mechanics); tenancy owns the action
  semantics and calls the consumer.
* Guarantees: new INV-STAFF-ACTION-PROOF-001; INV-WEBAUTHN-STEP-UP-001 and
  INV-WEBAUTHN-CHALLENGE-SINGLE-USE-001 unchanged; INV-TENANT-001 (RLS enabled, tenant
  policy; no table privilege for runtime roles, definer functions only).
* Change class: CONTROLLED additive. No backfill.
* Locks: finalize = proof row -> authority (share) -> identity (share) -> credential ->
  session (same order as step-up). Consume = proof row FOR UPDATE, session share; it runs
  after the caller's staff locks.
* Roll-forward only.
* Falsification: tests/db/test_webauthn_action_proofs.py,
  tests/e2e/test_staff_action_proof_http.py.
"""

from alembic import op

revision: str = "0045_webauthn_action_proofs"
down_revision: str | None = "0044_receivable_plans"
branch_labels: str | None = None
depends_on: str | None = None

_SCHEMA = r"""
CREATE TABLE request_engine.webauthn_action_proofs (
    id uuid NOT NULL,
    native_identity_id uuid NOT NULL,
    session_id uuid NOT NULL,
    organization_id uuid NOT NULL,
    principal_id uuid NOT NULL,
    action_kind text NOT NULL,
    action_digest bytea NOT NULL,
    challenge_digest bytea NOT NULL,
    status text DEFAULT 'pending' NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    challenge_expires_at timestamp with time zone NOT NULL,
    credential_row_id uuid,
    proof_digest bytea,
    issued_at timestamp with time zone,
    proof_expires_at timestamp with time zone,
    consumed_at timestamp with time zone,
    consumed_command text,
    CONSTRAINT webauthn_action_proofs_pkey PRIMARY KEY (id),
    CONSTRAINT webauthn_action_proofs_challenge_key UNIQUE (challenge_digest),
    CONSTRAINT webauthn_action_proofs_proof_key UNIQUE (proof_digest),
    CONSTRAINT webauthn_action_proofs_identity_fkey FOREIGN KEY (native_identity_id)
        REFERENCES request_engine.native_identities(id),
    CONSTRAINT webauthn_action_proofs_principal_fkey FOREIGN KEY (organization_id, principal_id)
        REFERENCES request_engine.principals(organization_id, id),
    CONSTRAINT webauthn_action_proofs_kind_check
        CHECK (length(action_kind) <= 100 AND action_kind ~ '^[a-z][a-z_]*(\.[a-z][a-z_]*)+$'),
    CONSTRAINT webauthn_action_proofs_digest_check CHECK (
        octet_length(action_digest) = 32 AND octet_length(challenge_digest) = 32
        AND (proof_digest IS NULL OR octet_length(proof_digest) = 32)),
    CONSTRAINT webauthn_action_proofs_status_check
        CHECK (status IN ('pending', 'issued', 'consumed', 'expired')),
    CONSTRAINT webauthn_action_proofs_challenge_ttl_check CHECK (
        challenge_expires_at > created_at
        AND challenge_expires_at <= created_at + interval '120 seconds'),
    CONSTRAINT webauthn_action_proofs_lifecycle_check CHECK (
        (status IN ('pending', 'expired')
            AND credential_row_id IS NULL AND proof_digest IS NULL AND issued_at IS NULL
            AND proof_expires_at IS NULL AND consumed_at IS NULL AND consumed_command IS NULL)
        OR (status = 'issued'
            AND credential_row_id IS NOT NULL AND proof_digest IS NOT NULL
            AND issued_at IS NOT NULL AND proof_expires_at IS NOT NULL
            AND consumed_at IS NULL AND consumed_command IS NULL)
        OR (status = 'consumed'
            AND credential_row_id IS NOT NULL AND proof_digest IS NOT NULL
            AND issued_at IS NOT NULL AND proof_expires_at IS NOT NULL
            AND consumed_at IS NOT NULL AND consumed_command IS NOT NULL)),
    CONSTRAINT webauthn_action_proofs_proof_ttl_check CHECK (
        proof_expires_at IS NULL OR (proof_expires_at > issued_at
            AND proof_expires_at <= issued_at + interval '120 seconds')),
    CONSTRAINT webauthn_action_proofs_command_check CHECK (
        consumed_command IS NULL OR length(btrim(consumed_command)) BETWEEN 1 AND 100)
);
ALTER TABLE request_engine.webauthn_action_proofs OWNER TO request_engine_schema_owner;
CREATE INDEX webauthn_action_proofs_session_pending_idx
    ON request_engine.webauthn_action_proofs (session_id) WHERE status = 'pending';
ALTER TABLE request_engine.webauthn_action_proofs ENABLE ROW LEVEL SECURITY;
-- No runtime role holds a table privilege; the definer functions below are the only
-- path. The tenant policy keeps the table inside the tenant RLS catalog contract.
CREATE POLICY tenant_isolation ON request_engine.webauthn_action_proofs
    USING (organization_id = request_engine.current_organization_id())
    WITH CHECK (organization_id = request_engine.current_organization_id());
REVOKE ALL ON request_engine.webauthn_action_proofs FROM PUBLIC;

CREATE FUNCTION request_auth.create_webauthn_action_challenge(
    p_id uuid, p_session_id uuid, p_native_identity_id uuid, p_organization_id uuid,
    p_principal_id uuid, p_action_kind text, p_action_digest bytea,
    p_challenge_digest bytea, p_expires_at timestamp with time zone)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
BEGIN
    IF p_id IS NULL OR p_session_id IS NULL OR p_native_identity_id IS NULL
       OR p_organization_id IS NULL OR p_principal_id IS NULL OR p_action_kind IS NULL
       OR p_action_digest IS NULL OR octet_length(p_action_digest) <> 32
       OR p_challenge_digest IS NULL OR octet_length(p_challenge_digest) <> 32
       OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp()
    THEN
        RETURN false;
    END IF;
    PERFORM 1
      FROM request_engine.native_sessions AS s
      JOIN request_engine.native_identities AS i ON i.id = s.native_identity_id
      JOIN request_engine.identity_authorities AS a ON a.id = i.identity_authority_id
     WHERE s.id = p_session_id AND s.native_identity_id = p_native_identity_id
       AND s.status = 'active' AND s.expires_at > clock_timestamp()
       AND s.session_epoch = i.session_epoch AND NOT s.recovery_derived
       AND i.status = 'active' AND a.kind = 'native' AND a.status = 'active';
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM set_config('request_engine.organization_id', p_organization_id::text, true);
    PERFORM 1
      FROM request_engine.principals AS p
      JOIN request_engine.identity_bindings AS b
        ON b.principal_id = p.id AND b.organization_id = p.organization_id
       AND b.status = 'active' AND b.subject_id = p_native_identity_id::text
      JOIN request_engine.native_identities AS i
        ON i.id = p_native_identity_id AND i.identity_authority_id = b.identity_authority_id
     WHERE p.id = p_principal_id AND p.organization_id = p_organization_id AND p.active
       AND p.principal_kind = 'human' AND p.principal_plane = 'tenant';
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(
        hashtextextended('webauthn_action|' || p_session_id::text, 0));
    UPDATE request_engine.webauthn_action_proofs SET status = 'expired'
     WHERE session_id = p_session_id AND status = 'pending';
    INSERT INTO request_engine.webauthn_action_proofs (
        id, native_identity_id, session_id, organization_id, principal_id,
        action_kind, action_digest, challenge_digest, challenge_expires_at)
    VALUES (p_id, p_native_identity_id, p_session_id, p_organization_id, p_principal_id,
        p_action_kind, p_action_digest, p_challenge_digest,
        -- Clamp to the 120 s ceiling; the table CHECK is the backstop.
        LEAST(p_expires_at, clock_timestamp() + interval '120 seconds'));
    RETURN true;
END
$$;
ALTER FUNCTION request_auth.create_webauthn_action_challenge(uuid, uuid, uuid, uuid, uuid,
    text, bytea, bytea, timestamp with time zone) OWNER TO request_engine_schema_owner;

CREATE FUNCTION request_auth.read_webauthn_action_challenge(p_challenge_digest bytea)
    RETURNS TABLE (id uuid, session_id uuid, native_identity_id uuid, organization_id uuid,
        principal_id uuid, action_kind text, action_digest bytea,
        challenge_expires_at timestamp with time zone)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
    SELECT p.id, p.session_id, p.native_identity_id, p.organization_id, p.principal_id,
           p.action_kind, p.action_digest, p.challenge_expires_at
      FROM request_engine.webauthn_action_proofs AS p
     WHERE p.challenge_digest = p_challenge_digest AND p.status = 'pending'
       AND p.challenge_expires_at > clock_timestamp()
$$;
ALTER FUNCTION request_auth.read_webauthn_action_challenge(bytea)
    OWNER TO request_engine_schema_owner;

CREATE FUNCTION request_auth.finalize_webauthn_action_proof(
    p_challenge_digest bytea, p_credential_row_id uuid, p_session_id uuid,
    p_native_identity_id uuid, p_sign_count bigint, p_backup_eligible boolean,
    p_user_verified boolean, p_proof_digest bytea,
    p_proof_expires_at timestamp with time zone)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_proof request_engine.webauthn_action_proofs%ROWTYPE;
    v_session request_engine.native_sessions%ROWTYPE;
    v_credential_status text;
    v_identity_status text;
    v_identity_epoch bigint;
    v_methods text[];
BEGIN
    IF p_challenge_digest IS NULL OR octet_length(p_challenge_digest) <> 32
       OR p_credential_row_id IS NULL OR p_session_id IS NULL
       OR p_native_identity_id IS NULL OR p_sign_count < 0
       OR p_user_verified IS NOT TRUE
       OR p_proof_digest IS NULL OR octet_length(p_proof_digest) <> 32
       OR p_proof_expires_at IS NULL OR p_proof_expires_at <= clock_timestamp()
    THEN
        RETURN false;
    END IF;

    SELECT proof.* INTO v_proof
      FROM request_engine.webauthn_action_proofs AS proof
     WHERE proof.challenge_digest = p_challenge_digest AND proof.status = 'pending'
       AND proof.challenge_expires_at > clock_timestamp()
     FOR UPDATE;
    IF NOT FOUND OR v_proof.session_id IS DISTINCT FROM p_session_id
       OR v_proof.native_identity_id IS DISTINCT FROM p_native_identity_id THEN
        RETURN false;
    END IF;

    -- Canonical lock order (same as step-up): authority -> identity -> credential -> session.
    PERFORM 1
      FROM request_engine.identity_authorities AS authority
      JOIN request_engine.native_identities AS native_identity
        ON native_identity.identity_authority_id = authority.id
     WHERE native_identity.id = p_native_identity_id
       AND authority.kind = 'native' AND authority.status = 'active'
     FOR SHARE OF authority;
    IF NOT FOUND THEN RETURN false; END IF;

    SELECT identity.status, identity.session_epoch INTO v_identity_status, v_identity_epoch
      FROM request_engine.native_identities AS identity
     WHERE identity.id = p_native_identity_id
     FOR SHARE;
    IF NOT FOUND OR v_identity_status <> 'active' THEN RETURN false; END IF;

    SELECT status INTO v_credential_status
      FROM request_engine.webauthn_credentials
     WHERE id = p_credential_row_id AND native_identity_id = p_native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_credential_status <> 'active' THEN RETURN false; END IF;

    SELECT session.* INTO v_session
      FROM request_engine.native_sessions AS session
     WHERE session.id = p_session_id
     FOR UPDATE;
    IF NOT FOUND OR v_session.native_identity_id <> p_native_identity_id
       OR v_session.status <> 'active' OR v_session.expires_at <= clock_timestamp()
       OR v_session.session_epoch <> v_identity_epoch OR v_session.recovery_derived
    THEN
        RETURN false;
    END IF;
    IF v_proof.challenge_expires_at <= clock_timestamp() THEN RETURN false; END IF;

    UPDATE request_engine.webauthn_credentials
       SET sign_count = GREATEST(sign_count, p_sign_count),
           last_used_at = clock_timestamp(),
           user_verified = true,
           last_regression_at = CASE
               WHEN NOT p_backup_eligible AND p_sign_count > 0 AND sign_count > 0
                    AND p_sign_count < sign_count
               THEN clock_timestamp()
               ELSE last_regression_at
           END
     WHERE id = p_credential_row_id;

    v_methods := CASE
        WHEN 'webauthn' = ANY(v_session.authentication_methods)
            THEN v_session.authentication_methods
        ELSE v_session.authentication_methods || ARRAY['webauthn']::text[]
    END;
    UPDATE request_engine.native_sessions
       SET authentication_methods = v_methods,
           authentication_assurance = request_engine.derive_authentication_assurance(
               v_methods, true, v_session.recovery_derived),
           user_verified = true,
           last_authenticated_at = clock_timestamp(),
           last_seen_at = clock_timestamp()
     WHERE id = p_session_id;

    UPDATE request_engine.webauthn_action_proofs
       SET status = 'issued', credential_row_id = p_credential_row_id,
           proof_digest = p_proof_digest, issued_at = clock_timestamp(),
           proof_expires_at = LEAST(p_proof_expires_at,
               clock_timestamp() + interval '120 seconds')
     WHERE id = v_proof.id;
    RETURN true;
END
$$;
ALTER FUNCTION request_auth.finalize_webauthn_action_proof(bytea, uuid, uuid, uuid, bigint,
    boolean, boolean, bytea, timestamp with time zone) OWNER TO request_engine_schema_owner;

CREATE FUNCTION request_cmd.consume_webauthn_action_proof(
    p_proof_id uuid, p_proof_digest bytea, p_action_kind text, p_action_digest bytea,
    p_command text)
    RETURNS TABLE (proof_id uuid, credential_hash text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_org uuid := request_engine.current_organization_id();
    v_principal text := NULLIF(current_setting('request_engine.authenticated_principal_id',
        true), '');
    v_method text := NULLIF(current_setting('request_engine.authentication_method', true), '');
    v_session text := NULLIF(current_setting('request_engine.credential_id', true), '');
    v_proof request_engine.webauthn_action_proofs%ROWTYPE;
BEGIN
    IF v_org IS NULL OR v_principal IS NULL OR v_session IS NULL
       OR v_method IS DISTINCT FROM 'native_session'
       OR p_proof_id IS NULL OR p_proof_digest IS NULL OR octet_length(p_proof_digest) <> 32
       OR p_action_kind IS NULL OR p_action_digest IS NULL
       OR p_command IS NULL OR length(btrim(p_command)) NOT BETWEEN 1 AND 100
    THEN
        RAISE EXCEPTION 'Action proof is invalid' USING ERRCODE = 'RAP01';
    END IF;
    SELECT proof.* INTO v_proof
      FROM request_engine.webauthn_action_proofs AS proof
     WHERE proof.id = p_proof_id
     FOR UPDATE;
    IF NOT FOUND OR v_proof.proof_digest IS DISTINCT FROM p_proof_digest
       OR v_proof.status <> 'issued' OR v_proof.proof_expires_at <= clock_timestamp()
       OR v_proof.organization_id <> v_org OR v_proof.principal_id::text <> v_principal
       OR v_proof.session_id::text <> v_session
    THEN
        RAISE EXCEPTION 'Action proof is invalid' USING ERRCODE = 'RAP01';
    END IF;
    IF v_proof.action_kind <> p_action_kind OR v_proof.action_digest <> p_action_digest THEN
        RAISE EXCEPTION 'Action proof approves a different action' USING ERRCODE = 'RAP02';
    END IF;
    PERFORM 1
      FROM request_engine.native_sessions AS s
      JOIN request_engine.native_identities AS i ON i.id = s.native_identity_id
     WHERE s.id = v_proof.session_id AND s.status = 'active'
       AND s.expires_at > clock_timestamp() AND s.session_epoch = i.session_epoch
       AND i.status = 'active'
     FOR SHARE OF s;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Action proof is invalid' USING ERRCODE = 'RAP01';
    END IF;
    UPDATE request_engine.webauthn_action_proofs
       SET status = 'consumed', consumed_at = clock_timestamp(),
           consumed_command = btrim(p_command)
     WHERE id = v_proof.id;
    RETURN QUERY
        SELECT v_proof.id, encode(sha256(c.credential_id), 'hex')
          FROM request_engine.webauthn_credentials AS c
         WHERE c.id = v_proof.credential_row_id;
END
$$;
ALTER FUNCTION request_cmd.consume_webauthn_action_proof(uuid, bytea, text, bytea, text)
    OWNER TO request_engine_schema_owner;

REVOKE ALL ON FUNCTION request_auth.create_webauthn_action_challenge(uuid, uuid, uuid, uuid,
    uuid, text, bytea, bytea, timestamp with time zone) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_auth.read_webauthn_action_challenge(bytea) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_auth.finalize_webauthn_action_proof(bytea, uuid, uuid, uuid,
    bigint, boolean, boolean, bytea, timestamp with time zone) FROM PUBLIC;
REVOKE ALL ON FUNCTION request_cmd.consume_webauthn_action_proof(uuid, bytea, text, bytea, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_auth.create_webauthn_action_challenge(uuid, uuid, uuid, uuid,
    uuid, text, bytea, bytea, timestamp with time zone) TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_auth.read_webauthn_action_challenge(bytea)
    TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_auth.finalize_webauthn_action_proof(bytea, uuid, uuid, uuid,
    bigint, boolean, boolean, bytea, timestamp with time zone) TO request_engine_app;
GRANT EXECUTE ON FUNCTION request_cmd.consume_webauthn_action_proof(uuid, bytea, text, bytea,
    text) TO request_engine_app;
"""


def upgrade() -> None:
    op.get_bind().exec_driver_sql(_SCHEMA.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0045_webauthn_action_proofs is roll-forward only")
