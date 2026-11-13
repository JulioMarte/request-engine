"""Platform-scope action-bound passkey proofs and the account invitation phone (ADR 0024).

Owner request (2026-11-13): the platform owner approves "invite +1 809 … as the owner of a
new business" from a page with a passkey, exactly like a staff change (ADR 0023), but the
action has no organization: it is a platform-plane command
(``platform_account_invitation_create``, capability ``organization.provision``).

* ``webauthn_action_proofs.organization_id`` becomes nullable. A CHECK ties scope to kind:
  ``platform.*`` kinds have no organization, every other kind has one. A plain FK on
  ``principal_id`` covers platform rows (the composite tenant FK is skipped when the
  organization is NULL). RLS stays enabled with the tenant policy, so platform rows are
  invisible to every RLS-subject reader; no runtime role gains a table privilege.
* ``request_auth.create_webauthn_platform_action_challenge``: same session/identity
  checks as the tenant variant, then an active HUMAN Platform Principal bound (active
  platform IdentityBinding) to that native identity. The binding is read through the
  existing ``request_auth.read_platform_identity_bindings`` (FORCE RLS on bindings), so
  the table owner receives EXECUTE on it; it already owns and could disable RLS on the
  underlying table, so this widens nothing.
* ``request_platform.consume_webauthn_action_proof``: executed by
  ``request_platform_control`` inside the platform command transaction. Matches principal
  and native session from the trusted platform actor GUCs; the proof must be of platform
  scope (``RAP01`` otherwise); ``RAP02`` = same owner, different action.
* ``request_cmd.consume_webauthn_action_proof`` (tenant) is replaced in place to compare
  the organization with ``IS DISTINCT FROM``: a NULL-organization proof can never match
  a tenant command even if every other field did.
* ``account_invitations.recipient_phone_e164`` (optional, E.164, display/sharing only):
  ``create_account_invitation`` gains the parameter (old 10-argument signature dropped),
  ``read_account_invitations`` returns it (return type change => drop/create). EXECUTE
  grants present before the drop (e.g. the deployment's platform-read login) are
  captured and re-applied. The control definer gets column SELECT/INSERT, no UPDATE:
  the phone is immutable.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (ceremony mechanics); tenancy owns
  ``platform.account_invite`` and the account invitation.
* Guarantees: new INV-PLATFORM-ACTION-PROOF-001; INV-STAFF-ACTION-PROOF-001 strengthened
  (scope separation); INV-SELF-SERVICE-ACCOUNT-001 unchanged in meaning.
* Change class: CONTROLLED additive (nullable column, new CHECK/FK valid for existing
  rows, new functions, function signature change with ACL carry-over). No backfill.
* Locks: platform consume runs after ``create_account_invitation`` locked the Platform
  Principal (FOR UPDATE): principal -> proof row (FOR UPDATE) -> native session (FOR
  SHARE). Finalize keeps the ADR 0023 order proof -> authority -> identity -> credential
  -> session; no cycle.
* Roll-forward only.
* Falsification: tests/db/test_platform_action_proofs.py,
  tests/e2e/test_platform_action_proof_http.py.
"""

from alembic import op

revision: str = "0047_platform_action_proofs"
down_revision: str | None = "0046_staff_invitation_phone_role"
branch_labels: str | None = None
depends_on: str | None = None

_D = "request_platform_control_definer"
_CREATE_OLD = (
    "request_platform.create_account_invitation("
    "uuid, bytea, text, text, text, integer, timestamp with time zone, text, text, text)"
)
_CREATE_NEW = (
    "request_platform.create_account_invitation("
    "uuid, bytea, text, text, text, integer, timestamp with time zone, text, text, text, text)"
)
_READ = "request_platform.read_account_invitations(uuid, uuid, integer)"

_PROOF_SCHEMA = r"""
ALTER TABLE request_engine.webauthn_action_proofs
    ALTER COLUMN organization_id DROP NOT NULL,
    ADD CONSTRAINT webauthn_action_proofs_scope_check
        CHECK ((organization_id IS NULL) = (action_kind LIKE 'platform.%')),
    ADD CONSTRAINT webauthn_action_proofs_principal_id_fkey FOREIGN KEY (principal_id)
        REFERENCES request_engine.principals(id);

GRANT EXECUTE ON FUNCTION request_auth.read_platform_identity_bindings(uuid, text)
    TO request_engine_schema_owner;

CREATE FUNCTION request_auth.create_webauthn_platform_action_challenge(
    p_id uuid, p_session_id uuid, p_native_identity_id uuid, p_principal_id uuid,
    p_action_kind text, p_action_digest bytea, p_challenge_digest bytea,
    p_expires_at timestamp with time zone)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_authority uuid;
BEGIN
    IF p_id IS NULL OR p_session_id IS NULL OR p_native_identity_id IS NULL
       OR p_principal_id IS NULL OR p_action_kind IS NULL
       OR p_action_kind NOT LIKE 'platform.%'
       OR p_action_digest IS NULL OR octet_length(p_action_digest) <> 32
       OR p_challenge_digest IS NULL OR octet_length(p_challenge_digest) <> 32
       OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp()
    THEN
        RETURN false;
    END IF;
    SELECT a.id INTO v_authority
      FROM request_engine.native_sessions AS s
      JOIN request_engine.native_identities AS i ON i.id = s.native_identity_id
      JOIN request_engine.identity_authorities AS a ON a.id = i.identity_authority_id
     WHERE s.id = p_session_id AND s.native_identity_id = p_native_identity_id
       AND s.status = 'active' AND s.expires_at > clock_timestamp()
       AND s.session_epoch = i.session_epoch AND NOT s.recovery_derived
       AND i.status = 'active' AND a.kind = 'native' AND a.status = 'active';
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1
      FROM request_engine.principals AS p
     WHERE p.id = p_principal_id AND p.organization_id IS NULL AND p.active
       AND p.principal_kind = 'human' AND p.principal_plane = 'platform';
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1
      FROM request_auth.read_platform_identity_bindings(
               v_authority, p_native_identity_id::text) AS b
     WHERE b.principal_id = p_principal_id AND b.status = 'active';
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(
        hashtextextended('webauthn_action|' || p_session_id::text, 0));
    UPDATE request_engine.webauthn_action_proofs SET status = 'expired'
     WHERE session_id = p_session_id AND status = 'pending';
    INSERT INTO request_engine.webauthn_action_proofs (
        id, native_identity_id, session_id, organization_id, principal_id,
        action_kind, action_digest, challenge_digest, challenge_expires_at)
    VALUES (p_id, p_native_identity_id, p_session_id, NULL, p_principal_id,
        p_action_kind, p_action_digest, p_challenge_digest,
        LEAST(p_expires_at, clock_timestamp() + interval '120 seconds'));
    RETURN true;
END
$$;
ALTER FUNCTION request_auth.create_webauthn_platform_action_challenge(uuid, uuid, uuid, uuid,
    text, bytea, bytea, timestamp with time zone) OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_auth.create_webauthn_platform_action_challenge(uuid, uuid, uuid,
    uuid, text, bytea, bytea, timestamp with time zone) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_auth.create_webauthn_platform_action_challenge(uuid, uuid,
    uuid, uuid, text, bytea, bytea, timestamp with time zone) TO request_engine_app;

CREATE FUNCTION request_platform.consume_webauthn_action_proof(
    p_proof_id uuid, p_proof_digest bytea, p_action_kind text, p_action_digest bytea,
    p_command text)
    RETURNS TABLE (proof_id uuid, credential_hash text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_principal text := NULLIF(current_setting('request_engine.authenticated_principal_id',
        true), '');
    v_method text := NULLIF(current_setting('request_engine.authentication_method', true), '');
    v_session text := NULLIF(current_setting('request_engine.credential_id', true), '');
    v_proof request_engine.webauthn_action_proofs%ROWTYPE;
BEGIN
    IF v_principal IS NULL OR v_session IS NULL
       OR v_method IS DISTINCT FROM 'native_session'
       OR NULLIF(current_setting('request_engine.organization_id', true), '') IS NOT NULL
       OR p_proof_id IS NULL OR p_proof_digest IS NULL OR octet_length(p_proof_digest) <> 32
       OR p_action_kind IS NULL OR p_action_kind NOT LIKE 'platform.%'
       OR p_action_digest IS NULL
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
       OR v_proof.organization_id IS NOT NULL
       OR v_proof.principal_id::text IS DISTINCT FROM v_principal
       OR v_proof.session_id::text IS DISTINCT FROM v_session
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
ALTER FUNCTION request_platform.consume_webauthn_action_proof(uuid, bytea, text, bytea, text)
    OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION request_platform.consume_webauthn_action_proof(uuid, bytea, text, bytea,
    text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_platform.consume_webauthn_action_proof(uuid, bytea, text,
    bytea, text) TO request_platform_control;

CREATE OR REPLACE FUNCTION request_cmd.consume_webauthn_action_proof(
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
       OR p_action_kind IS NULL OR p_action_kind LIKE 'platform.%' OR p_action_digest IS NULL
       OR p_command IS NULL OR length(btrim(p_command)) NOT BETWEEN 1 AND 100
    THEN
        RAISE EXCEPTION 'Action proof is invalid' USING ERRCODE = 'RAP01';
    END IF;
    SELECT proof.* INTO v_proof
      FROM request_engine.webauthn_action_proofs AS proof
     WHERE proof.id = p_proof_id
     FOR UPDATE;
    -- ADR 0024: IS DISTINCT FROM, so a platform-scope (NULL organization) proof never
    -- passes this tenant check through SQL NULL semantics.
    IF NOT FOUND OR v_proof.proof_digest IS DISTINCT FROM p_proof_digest
       OR v_proof.status <> 'issued' OR v_proof.proof_expires_at <= clock_timestamp()
       OR v_proof.organization_id IS DISTINCT FROM v_org
       OR v_proof.principal_id::text IS DISTINCT FROM v_principal
       OR v_proof.session_id::text IS DISTINCT FROM v_session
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
"""

_INVITATION_PHONE = rf"""
ALTER TABLE request_engine.account_invitations
    ADD COLUMN recipient_phone_e164 text,
    ADD CONSTRAINT account_invitations_phone_check
        CHECK (recipient_phone_e164 IS NULL OR recipient_phone_e164 ~ '^\+[1-9][0-9]{{7,14}}$');
-- Readable and insertable by the control definer; never updatable (immutable).
GRANT SELECT (recipient_phone_e164), INSERT (recipient_phone_e164)
    ON TABLE request_engine.account_invitations TO {_D};

-- Carry EXECUTE grants made outside migrations (deployment logins) across the drop.
CREATE TEMPORARY TABLE re_0047_function_grants ON COMMIT DROP AS
SELECT CASE WHEN p.oid = '{_CREATE_OLD}'::regprocedure THEN 'create' ELSE 'read' END
           AS function_key,
       pg_get_userbyid(acl.grantee) AS grantee
  FROM pg_proc AS p, aclexplode(p.proacl) AS acl
 WHERE p.oid IN ('{_CREATE_OLD}'::regprocedure, '{_READ}'::regprocedure)
   AND acl.privilege_type = 'EXECUTE' AND acl.grantee <> 0 AND acl.grantee <> p.proowner;

DROP FUNCTION {_CREATE_OLD};
DROP FUNCTION {_READ};
"""

_PLATFORM_ACTOR = r"""
            BEGIN
                v_actor := NULLIF(current_setting(
                    'request_engine.authenticated_principal_id', true), '')::uuid;
                v_actor_revision := NULLIF(current_setting(
                    'request_engine.authority_revision', true), '')::bigint;
                v_correlation := NULLIF(current_setting(
                    'request_engine.correlation_id', true), '')::uuid;
            EXCEPTION WHEN invalid_text_representation THEN
                RAISE EXCEPTION 'Platform actor provenance is malformed' USING ERRCODE = '28000';
            END;
            IF v_actor IS NULL OR v_actor_revision IS NULL THEN
                RAISE EXCEPTION 'Platform actor provenance is required' USING ERRCODE = '28000';
            END IF;
            PERFORM 1 FROM request_engine.principals AS p
             WHERE p.id = v_actor AND p.principal_plane = 'platform'
               AND p.organization_id IS NULL AND p.active AND p.principal_kind = 'human'
               AND p.authority_revision = v_actor_revision
             FOR UPDATE OF p;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Current Platform Principal is unavailable or stale'
                    USING ERRCODE = '40001';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM request_engine.principal_authority_grants AS g
                 WHERE g.principal_id = v_actor AND g.principal_plane = 'platform'
                   AND g.authority_plane = 'platform'
                   AND g.capability_key = 'organization.provision' AND g.status = 'active'
            ) THEN
                RAISE EXCEPTION 'Current Platform Principal lacks organization.provision'
                    USING ERRCODE = '42501';
            END IF;
"""

_CREATE_FUNCTION = (
    r"""
CREATE FUNCTION request_platform.create_account_invitation(
    p_invitation_id uuid, p_token_digest bytea, p_token_fingerprint text,
    p_delivery_channel text, p_destination_email text, p_max_organizations integer,
    p_expires_at timestamp with time zone, p_provenance_reference text,
    p_idempotency_key_digest text, p_intent_digest text, p_recipient_phone_e164 text
) RETURNS TABLE(invitation_id uuid, created boolean, status text, revision bigint,
                delivery_status text, expires_at timestamp with time zone)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $fn$
        #variable_conflict use_column
        DECLARE
            v_actor uuid;
            v_actor_revision bigint;
            v_correlation uuid;
            v_existing record;
        BEGIN
            IF p_invitation_id IS NULL
               OR p_token_digest IS NULL OR octet_length(p_token_digest) <> 32
               OR p_token_fingerprint IS NULL OR p_token_fingerprint !~ '^[0-9a-f]{16}$'
               OR p_delivery_channel IS NULL
               OR p_delivery_channel NOT IN ('email', 'shared_code')
               OR (p_delivery_channel = 'email') <> (p_destination_email IS NOT NULL)
               OR p_max_organizations IS NULL OR p_max_organizations NOT BETWEEN 1 AND 10
               OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp()
               OR p_expires_at > clock_timestamp() + interval '7 days 1 minute'
               OR p_provenance_reference IS NULL
               OR length(btrim(p_provenance_reference)) NOT BETWEEN 1 AND 500
               OR p_idempotency_key_digest IS NULL
               OR p_idempotency_key_digest !~ '^[0-9a-f]{64}$'
               OR p_intent_digest IS NULL OR p_intent_digest !~ '^[0-9a-f]{64}$'
               OR (p_recipient_phone_e164 IS NOT NULL
                   AND p_recipient_phone_e164 !~ '^\+[1-9][0-9]{7,14}$')
            THEN
                RAISE EXCEPTION 'Account invitation input is invalid' USING ERRCODE = '22023';
            END IF;
"""
    + _PLATFORM_ACTOR
    + r"""
            SELECT i.id, i.status, i.revision, i.delivery_status, i.expires_at,
                   i.intent_digest
              INTO v_existing
              FROM request_engine.account_invitations AS i
             WHERE i.invited_by_principal_id = v_actor
               AND i.idempotency_key_digest = p_idempotency_key_digest;
            IF FOUND THEN
                IF v_existing.intent_digest <> p_intent_digest THEN
                    RAISE EXCEPTION 'Idempotency key conflicts with another invitation'
                        USING ERRCODE = 'RE409';
                END IF;
                RETURN QUERY SELECT v_existing.id, false, v_existing.status,
                    v_existing.revision, v_existing.delivery_status, v_existing.expires_at;
                RETURN;
            END IF;

            INSERT INTO request_engine.account_invitations (
                id, token_digest, token_fingerprint, delivery_channel, destination_email,
                max_organizations, delivery_status, invited_by_principal_id,
                provenance_reference, idempotency_key_digest, intent_digest, expires_at,
                recipient_phone_e164
            ) VALUES (
                p_invitation_id, p_token_digest, p_token_fingerprint, p_delivery_channel,
                p_destination_email, p_max_organizations,
                CASE WHEN p_delivery_channel = 'email' THEN 'pending' END,
                v_actor, btrim(p_provenance_reference), p_idempotency_key_digest,
                p_intent_digest, p_expires_at, p_recipient_phone_e164
            );
            INSERT INTO request_engine.account_invitation_facts (
                invitation_id, action, actor_principal_id, revision_before, revision_after,
                idempotency_key_digest, intent_digest, correlation_id
            ) VALUES (
                p_invitation_id, 'create', v_actor, 0, 1, p_idempotency_key_digest,
                p_intent_digest, v_correlation
            );
            RETURN QUERY SELECT p_invitation_id, true, 'pending'::text, 1::bigint,
                CASE WHEN p_delivery_channel = 'email' THEN 'pending' END::text,
                p_expires_at;
        END
        $fn$;
"""
)

_READ_FUNCTION = r"""
CREATE FUNCTION request_platform.read_account_invitations(
    p_invitation_id uuid, p_after uuid, p_limit integer
) RETURNS TABLE(invitation_id uuid, delivery_channel text, destination_email text,
                max_organizations integer, status text, expired boolean, revision bigint,
                delivery_status text, invited_by_principal_id uuid,
                native_identity_id uuid, entitlement_id uuid,
                organizations_created integer, created_at timestamp with time zone,
                expires_at timestamp with time zone, accepted_at timestamp with time zone,
                revoked_at timestamp with time zone, recipient_phone_e164 text)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
    AS $fn$
        #variable_conflict use_column
        DECLARE
            v_actor uuid;
            v_revision bigint;
        BEGIN
            BEGIN
                v_actor := NULLIF(current_setting(
                    'request_engine.authenticated_principal_id', true), '')::uuid;
                v_revision := NULLIF(current_setting(
                    'request_engine.authority_revision', true), '')::bigint;
            EXCEPTION WHEN invalid_text_representation THEN
                RAISE EXCEPTION 'Platform actor provenance is malformed' USING ERRCODE = '28000';
            END;
            IF v_actor IS NULL OR NOT EXISTS (
                SELECT 1 FROM request_engine.principals p
                JOIN request_engine.principal_authority_grants g ON g.principal_id = p.id
                WHERE p.id = v_actor AND p.principal_plane = 'platform'
                  AND p.principal_kind = 'human' AND p.active
                  AND p.authority_revision = v_revision
                  AND g.principal_plane = 'platform' AND g.authority_plane = 'platform'
                  AND g.capability_key = 'platform.organization.read' AND g.status = 'active'
            ) THEN
                RAISE EXCEPTION 'Current Platform Principal may not inspect account invitations'
                    USING ERRCODE = '42501';
            END IF;
            IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
                RAISE EXCEPTION 'Page limit must be between 1 and 100' USING ERRCODE = '22023';
            END IF;
            RETURN QUERY
            SELECT i.id, i.delivery_channel, i.destination_email, i.max_organizations,
                   i.status, (i.status = 'pending' AND i.expires_at <= statement_timestamp()),
                   i.revision, i.delivery_status, i.invited_by_principal_id,
                   i.native_identity_id, e.id, e.organizations_created, i.created_at,
                   i.expires_at, i.accepted_at, i.revoked_at, i.recipient_phone_e164
              FROM request_engine.account_invitations AS i
              LEFT JOIN request_engine.account_entitlements AS e
                     ON e.source_invitation_id = i.id
             WHERE (p_invitation_id IS NULL OR i.id = p_invitation_id)
               AND (p_after IS NULL OR i.id > p_after)
             ORDER BY i.id
             LIMIT CASE WHEN p_invitation_id IS NULL THEN p_limit + 1 ELSE 1 END;
        END
        $fn$;
"""

_FUNCTION_ACL = rf"""
ALTER FUNCTION {_CREATE_NEW} OWNER TO {_D};
ALTER FUNCTION {_READ} OWNER TO {_D};
REVOKE ALL ON FUNCTION {_CREATE_NEW} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_READ} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {_CREATE_NEW} TO request_platform_control;
DO $grants$
DECLARE
    v_grant record;
BEGIN
    FOR v_grant IN SELECT function_key, grantee FROM re_0047_function_grants LOOP
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION %s TO %I',
            CASE WHEN v_grant.function_key = 'create' THEN '{_CREATE_NEW}' ELSE '{_READ}' END,
            v_grant.grantee);
    END LOOP;
END
$grants$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (
        _PROOF_SCHEMA,
        _INVITATION_PHONE,
        _CREATE_FUNCTION,
        _READ_FUNCTION,
        _FUNCTION_ACL,
    ):
        bind.exec_driver_sql(statement.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0047_platform_action_proofs is roll-forward only")
