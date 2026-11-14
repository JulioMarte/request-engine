"""Passkey-first enrollment, recovery by email with a new passkey, recovery cool-down (ADR 0026).

Owner decision (2026-11-13): people forget passwords; the device screen lock (PIN, pattern,
fingerprint, face) is their sign-in; recovery codes are too much; a verified email may
restore the account.

* ``native_passkey_enrollments`` (private, global): one short-lived, single-use ceremony that
  registers a passkey WITHOUT a session. It is bound to exactly one proof of entitlement:
  an owner account invitation code, a staff invitation proof, or an emailed recovery proof.
  Only digests are stored (enrollment handle, WebAuthn challenge, binding proof).
* ``request_auth.begin_native_passkey_enrollment`` / ``read_native_passkey_enrollment``:
  open and read a ceremony. A new ceremony for the same proof expires the previous one.
* ``request_auth.finalize_native_passkey_enrollment`` (internal; not granted to runtime
  logins): consumes the ceremony and writes credential + ``registered`` fact + a
  WebAuthn-anchored session in the caller's transaction; raises ``REPK1`` so the caller's
  earlier writes roll back.
* ``request_auth.enroll_account_invitation_with_passkey`` (owner
  ``request_platform_control_definer``, as ``enroll_account_invitation``): identity without a
  password + passkey + accepted invitation + entitlement + session, one transaction.
* ``request_auth.enroll_staff_invitee_with_passkey``: identity without a password + passkey +
  session for the holder of a PENDING staff invitation proof. The invitation is not consumed
  here: acceptance stays the tenancy command it is today, called with the returned session.
* ``request_auth.recover_native_identity_with_passkey``: consumes an emailed recovery proof
  exactly like ``consume_native_recovery_intent`` (same lock order authority -> identity ->
  intent, same governed-case linkage, session epoch bump, every session revoked, restricted
  posture + ``recovery_started`` fact with method ``email_passkey``) but registers a passkey
  instead of replacing a password, and opens the first session of the new epoch.
* ``request_auth.queue_native_verified_recovery_by_address``: the neutral recovery request
  may name the verified recovery email instead of the login handle.
* ``request_auth.read_native_sign_in_methods``: has-password / passkeys / verified emails.
* Cool-down: ``complete_native_recovery`` and ``complete_native_recovery_with_password`` gain
  ``p_cooldown_seconds`` (old signatures dropped, EXECUTE grants carried over). A recovery
  that came through a delivered proof (``delivered_recovery_proof``, ``email_passkey``)
  cannot be completed before ``last_recovered_at + cool-down``; offline recovery codes are
  unaffected. NULL, negative or > 30 days fails closed.
* "Credentialed native identity" now means an active password OR an active passkey, as
  INV-CONTROLLER-CONTINUITY-001 already states ("password credentials are one supported path"):
  ``request_auth.lock_credentialed_native_identity`` and
  ``request_engine.principal_is_effective_tenant_controller`` are replaced in place (same
  signature, owner and grants). Without this a passkey-only owner could not create a
  business nor count as its controller. The platform-plane functions are NOT changed: a
  Platform Owner still needs a password and recovery codes.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (native identity credentials); tenancy owns the
  account-invitation consumption inside ``enroll_account_invitation_with_passkey``.
* Guarantees: new INV-PASSKEY-FIRST-ENROLLMENT-001, INV-RECOVERY-EMAIL-PASSKEY-001,
  INV-RECOVERY-COOLDOWN-001; INV-CONTROLLER-CONTINUITY-001 implemented for passkey-only identities.
* Change class: CONTROLLED additive (new private table and functions) plus two in-place
  function replacements and two signature changes with ACL carry-over. No backfill.
* Locks: account invitation row (FOR UPDATE) -> issuer principal (SHARE) -> identity insert
  -> ceremony row (FOR UPDATE) -> identity (FOR UPDATE). Recovery: authority (SHARE) ->
  identity (FOR UPDATE) -> intent (FOR UPDATE) -> ceremony row. The ceremony row is only
  ever locked after the identity, never before it.
* Concurrency: two completions of one invitation serialize on the invitation row; the
  loser sees ``accepted`` and returns no row. Two completions of one ceremony serialize on
  the ceremony row; the loser raises ``REPK1``.
* Tenant/RLS: the table is global and private (no runtime grants). Staff invitations are
  read through the existing ``request_auth.staff_invitation_target`` definer and the
  transaction-local tenant GUC, exactly as ``lock_staff_invitation_acceptance`` does.
* Roll-forward only.
* Falsification: tests/db/test_passkey_first_enrollment.py,
  tests/e2e/test_native_passkey_first_enrollment_http.py,
  tests/e2e/test_native_email_passkey_recovery_http.py.
"""

from alembic import op

revision: str = "0049_passkey_first_enrollment"
down_revision: str | None = "0048_passkey_self_service"
branch_labels: str | None = None
depends_on: str | None = None

_D = "request_platform_control_definer"
_COMPLETE_OLD = "request_auth.complete_native_recovery(uuid)"
_COMPLETE_NEW = "request_auth.complete_native_recovery(uuid, integer)"
_COMPLETE_PASSWORD_OLD = (
    "request_auth.complete_native_recovery_with_password(uuid, uuid, bigint, text)"
)
_COMPLETE_PASSWORD_NEW = (
    "request_auth.complete_native_recovery_with_password(uuid, uuid, bigint, text, integer)"
)
_FINALIZE = (
    "request_auth.finalize_native_passkey_enrollment(uuid, bytea, bytea, text, bytea, uuid, "
    "uuid, bytea, bytea, bigint, text, boolean, boolean, boolean, text, text, uuid, bytea, "
    "text, timestamp with time zone)"
)
_BEGIN = (
    "request_auth.begin_native_passkey_enrollment(uuid, text, bytea, uuid, uuid, text, bytea, "
    "bytea, bytea, timestamp with time zone)"
)
_READ = "request_auth.read_native_passkey_enrollment(uuid, bytea)"
_ENROLL_ACCOUNT = (
    "request_auth.enroll_account_invitation_with_passkey(uuid, bytea, uuid, uuid, text, uuid, "
    "bytea, bytea, uuid, bytea, bytea, bigint, text, boolean, boolean, boolean, text, text, "
    "uuid, bytea, text, timestamp with time zone)"
)
_ENROLL_STAFF = (
    "request_auth.enroll_staff_invitee_with_passkey(uuid, uuid, bytea, uuid, text, uuid, "
    "bytea, bytea, uuid, bytea, bytea, bigint, text, boolean, boolean, boolean, text, text, "
    "uuid, bytea, text, timestamp with time zone)"
)
_RECOVER = (
    "request_auth.recover_native_identity_with_passkey(uuid, bytea, uuid, bytea, bytea, uuid, "
    "bytea, bytea, bigint, text, boolean, boolean, boolean, text, text, uuid, bytea, text, "
    "timestamp with time zone)"
)
_RECOVERY_IDENTITY = "request_auth.read_native_recovery_intent_identity(uuid, bytea)"
_QUEUE_BY_ADDRESS = "request_auth.queue_native_verified_recovery_by_address(uuid, text, uuid)"
_SIGN_IN_METHODS = "request_auth.read_native_sign_in_methods(uuid)"
_ACCOUNT_PENDING = "request_auth.account_invitation_pending(bytea)"
_STAFF_ENROLLABLE = "request_auth.staff_invitation_enrollable(uuid, text)"

_SCHEMA = r"""
CREATE TABLE request_engine.native_passkey_enrollments (
    id uuid NOT NULL PRIMARY KEY,
    purpose text NOT NULL,
    binding_digest bytea NOT NULL,
    reference_id uuid,
    native_identity_id uuid NOT NULL,
    login_handle text,
    user_handle bytea NOT NULL,
    handle_digest bytea NOT NULL,
    challenge_digest bytea NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_at timestamp with time zone,
    CONSTRAINT native_passkey_enrollments_challenge_key UNIQUE (challenge_digest),
    CONSTRAINT native_passkey_enrollments_purpose_check CHECK (
        purpose = ANY (ARRAY['account_invitation'::text, 'staff_invitation'::text,
                             'recovery'::text])),
    CONSTRAINT native_passkey_enrollments_digest_check CHECK (
        octet_length(binding_digest) = 32 AND octet_length(handle_digest) = 32
        AND octet_length(challenge_digest) = 32
        AND octet_length(user_handle) BETWEEN 16 AND 64),
    CONSTRAINT native_passkey_enrollments_reference_check CHECK (
        (purpose = 'account_invitation') = (reference_id IS NULL)),
    CONSTRAINT native_passkey_enrollments_login_check CHECK (
        (purpose = 'recovery') = (login_handle IS NULL)
        AND (login_handle IS NULL OR (login_handle = lower(btrim(login_handle))
             AND length(login_handle) BETWEEN 1 AND 320))),
    CONSTRAINT native_passkey_enrollments_status_check CHECK (
        status = ANY (ARRAY['pending'::text, 'consumed'::text, 'expired'::text])),
    CONSTRAINT native_passkey_enrollments_lifecycle_check CHECK (
        (status = 'consumed') = (consumed_at IS NOT NULL)),
    CONSTRAINT native_passkey_enrollments_expiry_check CHECK (expires_at > created_at)
);
CREATE INDEX native_passkey_enrollments_binding_idx
    ON request_engine.native_passkey_enrollments (purpose, binding_digest)
    WHERE status = 'pending';
CREATE INDEX native_passkey_enrollments_expiry_idx
    ON request_engine.native_passkey_enrollments (expires_at);
ALTER TABLE request_engine.native_passkey_enrollments OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.native_passkey_enrollments FROM PUBLIC;
"""

_PROOF_CHECKS = r"""
CREATE FUNCTION request_auth.account_invitation_pending(p_token_digest bytea)
    RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
    SELECT EXISTS (
        SELECT 1 FROM request_engine.account_invitations AS i
         WHERE i.token_digest = p_token_digest AND i.status = 'pending'
           AND i.expires_at > clock_timestamp())
$$;

-- Staff invitations are tenant rows under FORCE RLS. Same reach as
-- request_cmd.lock_staff_invitation_acceptance: the proof resolves its tenant through the
-- existing definer, and the tenant GUC is set only for this read and then restored.
CREATE FUNCTION request_auth.staff_invitation_enrollable(p_id uuid, p_digest text)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_org uuid;
    v_previous text;
    v_found boolean;
BEGIN
    IF p_id IS NULL OR p_digest IS NULL OR p_digest !~ '^[0-9a-f]{64}$' THEN
        RETURN false;
    END IF;
    v_org := request_auth.staff_invitation_target(p_id, p_digest);
    IF v_org IS NULL THEN RETURN false; END IF;
    v_previous := coalesce(current_setting('request_engine.organization_id', true), '');
    PERFORM set_config('request_engine.organization_id', v_org::text, true);
    SELECT EXISTS (
        SELECT 1 FROM request_engine.staff_invitations AS i
         WHERE i.id = p_id AND i.token_digest = p_digest AND i.status = 'pending'
           AND i.expires_at > clock_timestamp())
      INTO v_found;
    PERFORM set_config('request_engine.organization_id', v_previous, true);
    RETURN v_found;
END
$$;

CREATE FUNCTION request_auth.read_native_recovery_intent_identity(
    p_recovery_id uuid, p_token_digest bytea)
    RETURNS uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
    SELECT intent.native_identity_id
      FROM request_engine.native_recovery_intents AS intent
      JOIN request_engine.native_identities AS identity
        ON identity.id = intent.native_identity_id
      JOIN request_engine.identity_authorities AS authority
        ON authority.id = identity.identity_authority_id
     WHERE intent.id = p_recovery_id AND intent.token_digest = p_token_digest
       AND intent.status = 'pending' AND intent.expires_at > clock_timestamp()
       AND identity.status = 'active'
       AND authority.kind = 'native' AND authority.status = 'active'
$$;

CREATE FUNCTION request_auth.read_native_sign_in_methods(p_native_identity_id uuid)
    RETURNS TABLE(has_password boolean, active_passkeys bigint,
                  verified_recovery_addresses bigint)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
    SELECT EXISTS (
               SELECT 1 FROM request_engine.native_credentials AS c
                WHERE c.native_identity_id = identity.id AND c.kind = 'password'
                  AND c.status = 'active'),
           (SELECT count(*) FROM request_engine.webauthn_credentials AS w
             WHERE w.native_identity_id = identity.id AND w.status = 'active'),
           (SELECT count(*) FROM request_engine.native_recovery_addresses AS a
             WHERE a.native_identity_id = identity.id AND a.status = 'verified')
      FROM request_engine.native_identities AS identity
     WHERE identity.id = p_native_identity_id AND identity.status = 'active'
$$;
"""

_CEREMONY = r"""
CREATE FUNCTION request_auth.begin_native_passkey_enrollment(
    p_id uuid, p_purpose text, p_binding_digest bytea, p_reference_id uuid,
    p_native_identity_id uuid, p_login_handle text, p_user_handle bytea,
    p_handle_digest bytea, p_challenge_digest bytea, p_expires_at timestamp with time zone)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
BEGIN
    IF p_id IS NULL OR p_purpose IS NULL
       OR p_purpose NOT IN ('account_invitation', 'staff_invitation', 'recovery')
       OR p_binding_digest IS NULL OR octet_length(p_binding_digest) <> 32
       OR p_native_identity_id IS NULL
       OR p_user_handle IS NULL OR octet_length(p_user_handle) NOT BETWEEN 16 AND 64
       OR p_handle_digest IS NULL OR octet_length(p_handle_digest) <> 32
       OR p_challenge_digest IS NULL OR octet_length(p_challenge_digest) <> 32
       OR p_expires_at IS NULL OR p_expires_at <= clock_timestamp()
       OR p_expires_at > clock_timestamp() + interval '10 minutes'
       OR (p_purpose = 'account_invitation') <> (p_reference_id IS NULL)
       OR (p_purpose = 'recovery') <> (p_login_handle IS NULL)
       OR (p_login_handle IS NOT NULL AND (p_login_handle <> lower(btrim(p_login_handle))
           OR length(p_login_handle) NOT BETWEEN 1 AND 320))
    THEN
        RETURN false;
    END IF;

    -- The ceremony exists only for a proof that is valid right now. Completion validates
    -- the proof again under its own lock; this check only avoids opening ceremonies for
    -- nothing.
    IF p_purpose = 'account_invitation' THEN
        IF NOT request_auth.account_invitation_pending(p_binding_digest) THEN
            RETURN false;
        END IF;
    ELSIF p_purpose = 'staff_invitation' THEN
        IF NOT request_auth.staff_invitation_enrollable(
            p_reference_id, encode(p_binding_digest, 'hex')) THEN
            RETURN false;
        END IF;
    ELSE
        IF request_auth.read_native_recovery_intent_identity(p_reference_id, p_binding_digest)
           IS DISTINCT FROM p_native_identity_id THEN
            RETURN false;
        END IF;
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended(
        'native_passkey_enrollment|' || p_purpose || '|' || encode(p_binding_digest, 'hex'), 0));
    -- One live ceremony per proof: a second device, or a retry, replaces the first.
    UPDATE request_engine.native_passkey_enrollments
       SET status = 'expired'
     WHERE status = 'pending' AND purpose = p_purpose AND binding_digest = p_binding_digest;
    -- Opportunistic bounded retention: nothing here is provenance (facts live elsewhere).
    DELETE FROM request_engine.native_passkey_enrollments
     WHERE id IN (
         SELECT e.id FROM request_engine.native_passkey_enrollments AS e
          WHERE e.expires_at < clock_timestamp() - interval '1 day'
          ORDER BY e.expires_at LIMIT 200 FOR UPDATE SKIP LOCKED);

    INSERT INTO request_engine.native_passkey_enrollments (
        id, purpose, binding_digest, reference_id, native_identity_id, login_handle,
        user_handle, handle_digest, challenge_digest, expires_at)
    VALUES (
        p_id, p_purpose, p_binding_digest, p_reference_id, p_native_identity_id,
        p_login_handle, p_user_handle, p_handle_digest, p_challenge_digest, p_expires_at);
    RETURN true;
END
$$;

CREATE FUNCTION request_auth.read_native_passkey_enrollment(p_id uuid, p_handle_digest bytea)
    RETURNS TABLE(purpose text, binding_digest bytea, reference_id uuid,
                  native_identity_id uuid, login_handle text, challenge_digest bytea)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
    SELECT e.purpose, e.binding_digest, e.reference_id, e.native_identity_id,
           e.login_handle, e.challenge_digest
      FROM request_engine.native_passkey_enrollments AS e
     WHERE e.id = p_id AND e.handle_digest = p_handle_digest
       AND e.status = 'pending' AND e.expires_at > clock_timestamp()
$$;

-- Internal: called only by the three completion functions below, inside their
-- transaction, after the identity row exists. Any refusal raises REPK1 so every earlier
-- write of the caller (identity, invitation, recovery) rolls back with it.
CREATE FUNCTION request_auth.finalize_native_passkey_enrollment(
    p_enrollment_id uuid, p_handle_digest bytea, p_challenge_digest bytea, p_purpose text,
    p_binding_digest bytea, p_native_identity_id uuid,
    p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea,
    p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state boolean,
    p_user_verified boolean, p_rp_id text, p_friendly_name text,
    p_session_id uuid, p_token_digest bytea, p_token_fingerprint text,
    p_session_expires_at timestamp with time zone)
    RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_enrollment request_engine.native_passkey_enrollments%ROWTYPE;
    v_epoch bigint;
    v_identity_status text;
BEGIN
    IF p_enrollment_id IS NULL OR p_handle_digest IS NULL OR p_challenge_digest IS NULL
       OR p_purpose IS NULL OR p_binding_digest IS NULL OR p_native_identity_id IS NULL
       OR p_credential_row_id IS NULL
       OR p_credential_id_bytes IS NULL
       OR octet_length(p_credential_id_bytes) NOT BETWEEN 16 AND 1023
       OR p_public_key IS NULL OR octet_length(p_public_key) = 0
       OR p_sign_count IS NULL OR p_sign_count < 0
       OR p_aaguid IS NULL OR p_aaguid !~ '^[0-9a-f]{32}$'
       OR p_backup_eligible IS NULL OR p_backup_state IS NULL
       -- The session below claims phishing-resistant assurance: user verification is
       -- mandatory, never inferred.
       OR p_user_verified IS NOT TRUE
       OR p_rp_id IS NULL OR char_length(p_rp_id) NOT BETWEEN 1 AND 253
       OR p_rp_id !~ '^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$'
       OR (p_friendly_name IS NOT NULL AND (char_length(p_friendly_name) NOT BETWEEN 1 AND 64
           OR p_friendly_name <> btrim(p_friendly_name)
           OR p_friendly_name ~ '[[:cntrl:]]'))
       OR p_session_id IS NULL
       OR p_token_digest IS NULL OR octet_length(p_token_digest) <> 32
       OR p_token_fingerprint IS NULL OR p_token_fingerprint !~ '^[0-9a-f]{16}$'
       OR p_session_expires_at IS NULL OR p_session_expires_at <= clock_timestamp()
    THEN
        RAISE EXCEPTION 'Passkey enrollment input is invalid' USING ERRCODE = 'REPK1';
    END IF;

    SELECT session_epoch, status INTO v_epoch, v_identity_status
      FROM request_engine.native_identities
     WHERE id = p_native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_identity_status <> 'active' THEN
        RAISE EXCEPTION 'Passkey enrollment identity is unavailable' USING ERRCODE = 'REPK1';
    END IF;

    SELECT e.* INTO v_enrollment
      FROM request_engine.native_passkey_enrollments AS e
     WHERE e.id = p_enrollment_id
     FOR UPDATE;
    IF NOT FOUND
       OR v_enrollment.status <> 'pending'
       OR v_enrollment.expires_at <= clock_timestamp()
       OR v_enrollment.handle_digest <> p_handle_digest
       OR v_enrollment.challenge_digest <> p_challenge_digest
       OR v_enrollment.purpose <> p_purpose
       OR v_enrollment.binding_digest <> p_binding_digest
       OR v_enrollment.native_identity_id <> p_native_identity_id
    THEN
        RAISE EXCEPTION 'Passkey enrollment is invalid, expired or already used'
            USING ERRCODE = 'REPK1';
    END IF;

    INSERT INTO request_engine.webauthn_credentials (
        id, native_identity_id, credential_id, public_key, sign_count, aaguid,
        backup_eligible, backup_state, user_verified, user_handle, rp_id, friendly_name,
        last_used_at)
    VALUES (
        p_credential_row_id, p_native_identity_id, p_credential_id_bytes, p_public_key,
        p_sign_count, p_aaguid, p_backup_eligible, p_backup_state, true,
        v_enrollment.user_handle, p_rp_id, p_friendly_name, clock_timestamp())
    ON CONFLICT (credential_id) DO NOTHING;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Passkey is already registered' USING ERRCODE = 'REPK1';
    END IF;

    INSERT INTO request_engine.webauthn_credential_facts (
        native_identity_id, webauthn_credential_id, event_kind, friendly_name)
    VALUES (p_native_identity_id, p_credential_row_id, 'registered', p_friendly_name);

    INSERT INTO request_engine.native_sessions (
        id, native_identity_id, password_credential_id, webauthn_credential_id,
        token_digest, token_fingerprint, session_epoch, expires_at,
        authentication_methods, authentication_assurance, user_verified, recovery_derived)
    VALUES (
        p_session_id, p_native_identity_id, NULL, p_credential_row_id, p_token_digest,
        p_token_fingerprint, v_epoch, p_session_expires_at, ARRAY['webauthn']::text[],
        request_engine.derive_authentication_assurance(ARRAY['webauthn']::text[], true, false),
        true, false);

    UPDATE request_engine.native_passkey_enrollments
       SET status = 'consumed', consumed_at = clock_timestamp()
     WHERE id = v_enrollment.id;
END
$$;
"""

_ENROLLMENT = r"""
CREATE FUNCTION request_auth.enroll_account_invitation_with_passkey(
    p_identity_authority_id uuid, p_token_digest bytea, p_native_identity_id uuid,
    p_entitlement_id uuid, p_login_handle text,
    p_enrollment_id uuid, p_handle_digest bytea, p_challenge_digest bytea,
    p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea,
    p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state boolean,
    p_user_verified boolean, p_rp_id text, p_friendly_name text,
    p_session_id uuid, p_session_token_digest bytea, p_session_token_fingerprint text,
    p_session_expires_at timestamp with time zone)
    RETURNS TABLE(invitation_id uuid, native_identity_id uuid, entitlement_id uuid,
                  max_organizations integer)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
#variable_conflict use_column
DECLARE
    v_invitation record;
BEGIN
    IF p_identity_authority_id IS NULL
       OR p_token_digest IS NULL OR octet_length(p_token_digest) <> 32
       OR p_native_identity_id IS NULL OR p_entitlement_id IS NULL
       OR p_login_handle IS NULL
       OR p_login_handle <> lower(btrim(p_login_handle))
       OR length(p_login_handle) NOT BETWEEN 1 AND 320
    THEN
        RETURN;
    END IF;
    SELECT i.id, i.status, i.revision, i.expires_at, i.max_organizations,
           i.invited_by_principal_id
      INTO v_invitation
      FROM request_engine.account_invitations AS i
     WHERE i.token_digest = p_token_digest
     FOR UPDATE;
    IF NOT FOUND OR v_invitation.status <> 'pending'
       OR v_invitation.expires_at <= clock_timestamp() THEN
        RETURN;
    END IF;
    -- Revoking the issuer's organization authority voids its pending invitations.
    PERFORM 1 FROM request_engine.principals AS p
      JOIN request_engine.principal_authority_grants AS g
        ON g.principal_id = p.id AND g.principal_plane = 'platform'
       AND g.authority_plane = 'platform'
       AND g.capability_key = 'organization.provision' AND g.status = 'active'
     WHERE p.id = v_invitation.invited_by_principal_id
       AND p.principal_plane = 'platform' AND p.organization_id IS NULL
       AND p.active AND p.principal_kind = 'human'
     FOR SHARE OF p;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    PERFORM 1 FROM request_engine.identity_authorities AS a
     WHERE a.id = p_identity_authority_id AND a.kind = 'native'
       AND a.status = 'active';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Native identity authority unavailable' USING ERRCODE = '55000';
    END IF;
    BEGIN
        INSERT INTO request_engine.native_identities (
            id, identity_authority_id, login_handle
        ) VALUES (p_native_identity_id, p_identity_authority_id, p_login_handle);
    EXCEPTION WHEN unique_violation THEN
        RAISE EXCEPTION 'Native login handle is unavailable' USING ERRCODE = '23505';
    END;
    -- No password credential: the passkey is the only credential of this identity.
    PERFORM request_auth.finalize_native_passkey_enrollment(
        p_enrollment_id, p_handle_digest, p_challenge_digest, 'account_invitation',
        p_token_digest, p_native_identity_id, p_credential_row_id, p_credential_id_bytes,
        p_public_key, p_sign_count, p_aaguid, p_backup_eligible, p_backup_state,
        p_user_verified, p_rp_id, p_friendly_name, p_session_id, p_session_token_digest,
        p_session_token_fingerprint, p_session_expires_at);
    UPDATE request_engine.account_invitations
       SET status = 'accepted', revision = revision + 1,
           native_identity_id = p_native_identity_id, accepted_at = clock_timestamp()
     WHERE id = v_invitation.id;
    INSERT INTO request_engine.account_entitlements (
        id, identity_authority_id, native_identity_id, entitlement_key,
        max_organizations, granted_by_principal_id, source_invitation_id
    ) VALUES (
        p_entitlement_id, p_identity_authority_id, p_native_identity_id,
        'account.organization.create', v_invitation.max_organizations,
        v_invitation.invited_by_principal_id, v_invitation.id
    );
    INSERT INTO request_engine.account_invitation_facts (
        invitation_id, action, native_identity_id, revision_before, revision_after
    ) VALUES (
        v_invitation.id, 'accept', p_native_identity_id, v_invitation.revision,
        v_invitation.revision + 1
    );
    RETURN QUERY SELECT v_invitation.id, p_native_identity_id, p_entitlement_id,
        v_invitation.max_organizations;
END
$$;

CREATE FUNCTION request_auth.enroll_staff_invitee_with_passkey(
    p_identity_authority_id uuid, p_staff_invitation_id uuid, p_token_digest bytea,
    p_native_identity_id uuid, p_login_handle text,
    p_enrollment_id uuid, p_handle_digest bytea, p_challenge_digest bytea,
    p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea,
    p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state boolean,
    p_user_verified boolean, p_rp_id text, p_friendly_name text,
    p_session_id uuid, p_session_token_digest bytea, p_session_token_fingerprint text,
    p_session_expires_at timestamp with time zone)
    RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
BEGIN
    IF p_identity_authority_id IS NULL OR p_staff_invitation_id IS NULL
       OR p_token_digest IS NULL OR octet_length(p_token_digest) <> 32
       OR p_native_identity_id IS NULL OR p_login_handle IS NULL
       OR p_login_handle <> lower(btrim(p_login_handle))
       OR length(p_login_handle) NOT BETWEEN 1 AND 320
    THEN
        RETURN NULL;
    END IF;
    -- The invitation only admits identity creation; it is consumed by acceptance.
    IF NOT request_auth.staff_invitation_enrollable(
        p_staff_invitation_id, encode(p_token_digest, 'hex')) THEN
        RETURN NULL;
    END IF;
    PERFORM 1 FROM request_engine.identity_authorities AS a
     WHERE a.id = p_identity_authority_id AND a.kind = 'native' AND a.status = 'active'
     FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Native identity authority unavailable' USING ERRCODE = '55000';
    END IF;
    BEGIN
        INSERT INTO request_engine.native_identities (
            id, identity_authority_id, login_handle
        ) VALUES (p_native_identity_id, p_identity_authority_id, p_login_handle);
    EXCEPTION WHEN unique_violation THEN
        RAISE EXCEPTION 'Native login handle is unavailable' USING ERRCODE = '23505';
    END;
    PERFORM request_auth.finalize_native_passkey_enrollment(
        p_enrollment_id, p_handle_digest, p_challenge_digest, 'staff_invitation',
        p_token_digest, p_native_identity_id, p_credential_row_id, p_credential_id_bytes,
        p_public_key, p_sign_count, p_aaguid, p_backup_eligible, p_backup_state,
        p_user_verified, p_rp_id, p_friendly_name, p_session_id, p_session_token_digest,
        p_session_token_fingerprint, p_session_expires_at);
    RETURN p_native_identity_id;
END
$$;
"""

_RECOVERY = r"""
CREATE FUNCTION request_auth.recover_native_identity_with_passkey(
    p_recovery_id uuid, p_token_digest bytea,
    p_enrollment_id uuid, p_handle_digest bytea, p_challenge_digest bytea,
    p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea,
    p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state boolean,
    p_user_verified boolean, p_rp_id text, p_friendly_name text,
    p_session_id uuid, p_session_token_digest bytea, p_session_token_fingerprint text,
    p_session_expires_at timestamp with time zone)
    RETURNS TABLE(recovered_identity_id uuid, recovered_login_handle text,
                  recovered_epoch bigint, recovered_at timestamp with time zone,
                  recovery_fact_id uuid)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_native_identity_id uuid;
    v_identity_status text;
    v_login_handle text;
    v_case_id uuid;
    v_case_revision_before bigint;
    v_case_revision_after bigint;
    v_recovery_epoch bigint;
    v_recovered_at timestamptz;
    v_fact_id uuid;
BEGIN
    IF p_recovery_id IS NULL OR p_token_digest IS NULL
       OR octet_length(p_token_digest) <> 32 THEN
        RETURN;
    END IF;
    -- Canonical authority -> identity -> intent lock order (as
    -- consume_native_recovery_intent). The first lookup is advisory and is revalidated
    -- after the authority and identity locks.
    SELECT intent.native_identity_id INTO v_native_identity_id
      FROM request_engine.native_recovery_intents AS intent
     WHERE intent.id = p_recovery_id AND intent.token_digest = p_token_digest
       AND intent.status = 'pending' AND intent.expires_at > clock_timestamp();
    IF NOT FOUND THEN RETURN; END IF;

    PERFORM 1
      FROM request_engine.identity_authorities AS authority
      JOIN request_engine.native_identities AS native_identity
        ON native_identity.identity_authority_id = authority.id
     WHERE native_identity.id = v_native_identity_id
       AND authority.kind = 'native' AND authority.status = 'active'
     FOR SHARE OF authority;
    IF NOT FOUND THEN RETURN; END IF;

    SELECT identity.status, identity.login_handle INTO v_identity_status, v_login_handle
      FROM request_engine.native_identities AS identity
     WHERE identity.id = v_native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_identity_status <> 'active' THEN RETURN; END IF;

    PERFORM 1
      FROM request_engine.native_recovery_intents AS intent
     WHERE intent.id = p_recovery_id AND intent.native_identity_id = v_native_identity_id
       AND intent.token_digest = p_token_digest
       AND intent.status = 'pending' AND intent.expires_at > clock_timestamp()
     FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;

    -- Every earlier session ends; existing credentials stay (a lost phone still needs its
    -- screen lock, and the person removes it from the passkey list afterwards).
    UPDATE request_engine.native_identities
       SET session_epoch = session_epoch + 1, revision = revision + 1,
           updated_at = clock_timestamp()
     WHERE id = v_native_identity_id;
    UPDATE request_engine.native_sessions
       SET status = 'revoked', revoked_at = clock_timestamp(),
           revocation_reason = 'credential_recovery'
     WHERE native_identity_id = v_native_identity_id AND status = 'active';

    UPDATE request_engine.native_recovery_intents
       SET status = 'consumed', consumed_at = clock_timestamp()
     WHERE id = p_recovery_id;
    UPDATE request_engine.native_recovery_intents
       SET status = 'revoked', revoked_at = clock_timestamp()
     WHERE native_identity_id = v_native_identity_id AND id <> p_recovery_id
       AND status = 'pending';

    -- Governed recovery linkage: a proof issued from a recovery case consumes that case
    -- atomically, whatever credential the person chooses to register.
    UPDATE request_engine.identity_recovery_cases
       SET status = 'consumed', consumed_at = clock_timestamp(),
           revision = revision + 1, updated_at = clock_timestamp()
     WHERE recovery_intent_id = p_recovery_id AND status = 'issued'
    RETURNING id, revision - 1, revision
         INTO v_case_id, v_case_revision_before, v_case_revision_after;
    IF FOUND THEN
        INSERT INTO request_engine.platform_identity_recovery_facts (
            id, case_id, action, actor_principal_id, actor_authentication_method,
            reason_code, external_case_reference, revision_before, revision_after,
            correlation_id, capability_key, idempotency_key_digest, intent_digest
        ) VALUES (
            uuidv7(), v_case_id, 'consume', NULL, NULL, NULL, NULL,
            v_case_revision_before, v_case_revision_after, NULL,
            'platform.identity.recovery_consume', NULL, NULL
        );
    END IF;

    v_recovered_at := clock_timestamp();
    INSERT INTO request_engine.native_identity_recovery_state (
        native_identity_id, state, recovery_epoch, revision, last_recovered_at,
        last_recovery_method, completed_at
    ) VALUES (
        v_native_identity_id, 'recovery_restricted', 1, 1, v_recovered_at,
        'email_passkey', NULL
    )
    ON CONFLICT (native_identity_id) DO UPDATE
       SET state = 'recovery_restricted',
           recovery_epoch = request_engine.native_identity_recovery_state.recovery_epoch + 1,
           revision = request_engine.native_identity_recovery_state.revision + 1,
           last_recovered_at = v_recovered_at,
           last_recovery_method = 'email_passkey',
           completed_at = NULL
    RETURNING recovery_epoch INTO v_recovery_epoch;

    INSERT INTO request_engine.native_identity_recovery_facts (
        native_identity_id, event_kind, recovery_epoch, recovery_method, correlation_id
    ) VALUES (
        v_native_identity_id, 'recovery_started', v_recovery_epoch, 'email_passkey',
        NULLIF(current_setting('request_engine.correlation_id', true), '')::uuid
    )
    RETURNING id INTO v_fact_id;

    -- Registers the passkey and opens the first session of the new epoch; a rejected
    -- ceremony raises and undoes the recovery (the emailed proof stays usable).
    PERFORM request_auth.finalize_native_passkey_enrollment(
        p_enrollment_id, p_handle_digest, p_challenge_digest, 'recovery',
        p_token_digest, v_native_identity_id, p_credential_row_id, p_credential_id_bytes,
        p_public_key, p_sign_count, p_aaguid, p_backup_eligible, p_backup_state,
        p_user_verified, p_rp_id, p_friendly_name, p_session_id, p_session_token_digest,
        p_session_token_fingerprint, p_session_expires_at);

    RETURN QUERY SELECT v_native_identity_id, v_login_handle, v_recovery_epoch,
        v_recovered_at, v_fact_id;
END
$$;

CREATE FUNCTION request_auth.queue_native_verified_recovery_by_address(
    p_identity_authority_id uuid, p_normalized_address text, p_request_id uuid)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_login_handle text;
BEGIN
    IF p_identity_authority_id IS NULL OR p_normalized_address IS NULL
       OR length(p_normalized_address) NOT BETWEEN 3 AND 320 OR p_request_id IS NULL
    THEN
        RETURN false;
    END IF;
    -- One address may be verified by more than one identity; the most recently verified
    -- one receives the proof. The public answer never says which, or whether any.
    SELECT identity.login_handle INTO v_login_handle
      FROM request_engine.native_recovery_addresses AS address
      JOIN request_engine.native_identities AS identity
        ON identity.id = address.native_identity_id
     WHERE address.kind = 'email' AND address.status = 'verified'
       AND address.normalized_address = p_normalized_address
       AND identity.identity_authority_id = p_identity_authority_id
       AND identity.status = 'active'
     ORDER BY address.verified_at DESC, address.id
     LIMIT 1;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    RETURN request_auth.queue_native_verified_recovery(
        p_identity_authority_id, v_login_handle, p_request_id);
END
$$;
"""

_COOLDOWN = rf"""
CREATE TEMPORARY TABLE re_0049_function_grants ON COMMIT DROP AS
SELECT CASE WHEN p.oid = '{_COMPLETE_OLD}'::regprocedure THEN 'complete' ELSE 'password' END
           AS function_key,
       pg_get_userbyid(acl.grantee) AS grantee
  FROM pg_proc AS p, aclexplode(p.proacl) AS acl
 WHERE p.oid IN ('{_COMPLETE_OLD}'::regprocedure, '{_COMPLETE_PASSWORD_OLD}'::regprocedure)
   AND acl.privilege_type = 'EXECUTE' AND acl.grantee <> 0 AND acl.grantee <> p.proowner;

DROP FUNCTION {_COMPLETE_OLD};
DROP FUNCTION {_COMPLETE_PASSWORD_OLD};

-- A recovery that arrived through a delivered proof (email) cannot be completed before the
-- cool-down ends: whoever controls the mailbox does not get authority-changing power at
-- once, and the real owner has time to see the notice. Offline recovery codes are a
-- possession proof issued to the person and are not delayed.
CREATE FUNCTION request_engine.native_recovery_cooldown_active(
    p_method text, p_last_recovered_at timestamp with time zone, p_cooldown_seconds integer)
    RETURNS boolean
    LANGUAGE sql
    SET search_path TO 'pg_catalog'
AS $$
    SELECT p_cooldown_seconds IS NULL OR p_cooldown_seconds < 0
        OR p_cooldown_seconds > 2592000
        OR (p_method IN ('delivered_recovery_proof', 'email_passkey')
            AND p_last_recovered_at IS NOT NULL
            AND p_last_recovered_at + make_interval(secs => p_cooldown_seconds)
                > clock_timestamp())
$$;

CREATE FUNCTION request_auth.complete_native_recovery(
    p_native_identity_id uuid, p_cooldown_seconds integer)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_state text;
    v_epoch bigint;
    v_method text;
    v_last_recovered_at timestamptz;
BEGIN
    IF p_native_identity_id IS NULL THEN
        RETURN false;
    END IF;

    PERFORM 1
      FROM request_engine.native_identities AS identity
      JOIN request_engine.identity_authorities AS authority
        ON authority.id = identity.identity_authority_id
     WHERE identity.id = p_native_identity_id
       AND identity.status = 'active'
       AND authority.kind = 'native'
       AND authority.status = 'active'
     FOR SHARE OF authority;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    SELECT state, recovery_epoch, last_recovery_method, last_recovered_at
      INTO v_state, v_epoch, v_method, v_last_recovered_at
      FROM request_engine.native_identity_recovery_state
     WHERE native_identity_id = p_native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_state = 'normal' THEN
        RETURN true;
    END IF;
    IF request_engine.native_recovery_cooldown_active(
        v_method, v_last_recovered_at, p_cooldown_seconds) THEN
        RETURN false;
    END IF;

    PERFORM 1
      FROM request_engine.webauthn_credentials AS credential
     WHERE credential.native_identity_id = p_native_identity_id
       AND credential.status = 'active';
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    UPDATE request_engine.native_identity_recovery_state
       SET state = 'normal',
           revision = revision + 1,
           completed_at = clock_timestamp()
     WHERE native_identity_id = p_native_identity_id;

    INSERT INTO request_engine.native_identity_recovery_facts (
        native_identity_id, event_kind, recovery_epoch, recovery_method, correlation_id
    ) VALUES (
        p_native_identity_id, 'recovery_completed', v_epoch, v_method,
        NULLIF(current_setting('request_engine.correlation_id', true), '')::uuid
    );
    RETURN true;
END
$$;

CREATE FUNCTION request_auth.complete_native_recovery_with_password(
    p_session_id uuid, p_credential_id uuid, p_expected_recovery_epoch bigint,
    p_expected_verifier text, p_cooldown_seconds integer)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
DECLARE
    v_identity uuid;
    v_epoch bigint;
    v_session request_engine.native_sessions%ROWTYPE;
    v_recovery request_engine.native_identity_recovery_state%ROWTYPE;
BEGIN
    SELECT * INTO v_session FROM request_engine.native_sessions WHERE id=p_session_id;
    v_identity := v_session.native_identity_id;
    IF NOT FOUND OR p_credential_id IS NULL OR p_expected_recovery_epoch IS NULL
       OR p_expected_verifier IS NULL
      THEN RETURN false; END IF;
    PERFORM 1 FROM request_engine.identity_authorities authority
      JOIN request_engine.native_identities identity ON identity.identity_authority_id=authority.id
      WHERE identity.id=v_identity AND authority.kind='native' AND authority.status='active'
      FOR SHARE OF authority;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT session_epoch INTO v_epoch FROM request_engine.native_identities
      WHERE id=v_identity AND status='active' FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM request_engine.native_credentials
      WHERE id=p_credential_id AND native_identity_id=v_identity
        AND kind='password' AND status='active' AND verifier=p_expected_verifier FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    IF v_session.password_credential_id IS NOT NULL THEN
        PERFORM 1 FROM request_engine.native_credentials
          WHERE id=v_session.password_credential_id AND native_identity_id=v_identity
            AND kind='password' AND status='active' FOR SHARE;
    ELSE
        PERFORM 1 FROM request_engine.webauthn_credentials
          WHERE id=v_session.webauthn_credential_id AND native_identity_id=v_identity
            AND status='active' FOR SHARE;
    END IF;
    IF NOT FOUND THEN RETURN false; END IF;
    SELECT * INTO v_recovery FROM request_engine.native_identity_recovery_state
      WHERE native_identity_id=v_identity FOR UPDATE;
    IF NOT FOUND OR v_recovery.state<>'recovery_restricted'
       OR v_recovery.recovery_epoch<>p_expected_recovery_epoch THEN RETURN false; END IF;
    IF request_engine.native_recovery_cooldown_active(
        v_recovery.last_recovery_method, v_recovery.last_recovered_at, p_cooldown_seconds)
      THEN RETURN false; END IF;
    SELECT * INTO v_session FROM request_engine.native_sessions
      WHERE id=p_session_id AND native_identity_id=v_identity FOR UPDATE;
    IF NOT FOUND OR v_session.status<>'active'
       OR v_session.session_epoch<>v_epoch OR v_session.expires_at<=clock_timestamp()
       THEN RETURN false; END IF;
    UPDATE request_engine.native_identity_recovery_state
      SET state='normal',revision=revision+1,completed_at=clock_timestamp()
      WHERE native_identity_id=v_identity;
    INSERT INTO request_engine.native_identity_recovery_facts(
        native_identity_id,event_kind,recovery_epoch,recovery_method,correlation_id
    ) VALUES(v_identity,'recovery_completed',v_recovery.recovery_epoch,
        v_recovery.last_recovery_method,
        NULLIF(current_setting('request_engine.correlation_id',true),'')::uuid);
    -- Do not rewrite the recovery-derived session. A fresh login is required.
    RETURN true;
END
$$;
"""

# INV-CONTROLLER-CONTINUITY-001: "at least one currently accepted authentication path ... Password
# credentials are one supported path, not the architectural definition of native
# reachability". Both functions keep signature, owner and grants (CREATE OR REPLACE).
_CREDENTIALED = r"""
CREATE OR REPLACE FUNCTION request_auth.lock_credentialed_native_identity(
    p_identity_authority_id uuid, p_native_identity_id uuid)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine'
AS $$
BEGIN
    PERFORM 1 FROM request_engine.identity_authorities
     WHERE id = p_identity_authority_id
       AND kind = 'native' AND status = 'active'
     FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;

    PERFORM 1
      FROM request_engine.native_identities AS native_identity
     WHERE native_identity.id = p_native_identity_id
       AND native_identity.identity_authority_id = p_identity_authority_id
       AND native_identity.status = 'active'
     FOR SHARE OF native_identity;
    IF NOT FOUND THEN RETURN false; END IF;

    PERFORM 1 FROM request_engine.native_credentials AS credential
     WHERE credential.native_identity_id = p_native_identity_id
       AND credential.kind = 'password' AND credential.status = 'active'
     FOR SHARE OF credential;
    IF FOUND THEN RETURN true; END IF;

    -- A passkey-only identity (ADR 0026) is credentialed by an active passkey.
    PERFORM 1 FROM request_engine.webauthn_credentials AS passkey
     WHERE passkey.native_identity_id = p_native_identity_id
       AND passkey.status = 'active'
     FOR SHARE OF passkey;
    RETURN FOUND;
END
$$;

CREATE OR REPLACE FUNCTION request_engine.principal_is_effective_tenant_controller(
    p_organization_id uuid, p_principal_id uuid)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $$
DECLARE
    v_binding record;
    v_authority_kind text;
    v_authority_status text;
BEGIN
    PERFORM 1
      FROM request_engine.principals AS principal
     WHERE principal.id = p_principal_id
       AND principal.principal_plane = 'tenant'
       AND principal.active;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    PERFORM 1
      FROM request_engine.staff_memberships AS membership
     WHERE membership.organization_id = p_organization_id
       AND membership.principal_id = p_principal_id
       AND membership.status = 'active';
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    IF (
        SELECT count(DISTINCT grant_row.capability_key)
          FROM request_engine.principal_authority_grants AS grant_row
         WHERE grant_row.organization_id = p_organization_id
           AND grant_row.principal_id = p_principal_id
           AND grant_row.status = 'active'
           AND grant_row.capability_key IN (
               'staff.manage_membership',
               'staff.manage_authority',
               'identity.bind'
           )
    ) <> 3 THEN
        RETURN false;
    END IF;

    FOR v_binding IN
        SELECT binding.identity_authority_id, binding.subject_id
          FROM request_engine.identity_bindings AS binding
         WHERE binding.organization_id = p_organization_id
           AND binding.principal_id = p_principal_id
           AND binding.principal_plane = 'tenant'
           AND binding.status = 'active'
         ORDER BY binding.id
    LOOP
        SELECT authority.kind, authority.status
          INTO v_authority_kind, v_authority_status
          FROM request_engine.identity_authorities AS authority
         WHERE authority.id = v_binding.identity_authority_id;
        IF NOT FOUND OR v_authority_status <> 'active' THEN
            CONTINUE;
        END IF;

        IF v_authority_kind = 'native' THEN
            -- Reachable = active identity with an accepted authentication path: an active
            -- password or an active passkey (ADR 0026).
            PERFORM 1
              FROM request_engine.native_identities AS identity
             WHERE identity.identity_authority_id = v_binding.identity_authority_id
               AND identity.id::text = v_binding.subject_id
               AND identity.status = 'active'
               AND (
                   EXISTS (
                       SELECT 1 FROM request_engine.native_credentials AS credential
                        WHERE credential.native_identity_id = identity.id
                          AND credential.kind = 'password'
                          AND credential.status = 'active')
                   OR EXISTS (
                       SELECT 1 FROM request_engine.webauthn_credentials AS passkey
                        WHERE passkey.native_identity_id = identity.id
                          AND passkey.status = 'active')
               );
            IF FOUND THEN
                RETURN true;
            END IF;
        ELSIF v_authority_kind = 'oidc' THEN
            -- A configured external authenticator counts; upstream network
            -- reachability and token revocation are not observable here.
            RETURN true;
        END IF;
    END LOOP;

    RETURN false;
END
$$;
"""

_ACL = rf"""
ALTER FUNCTION {_ACCOUNT_PENDING} OWNER TO {_D};
ALTER FUNCTION {_ENROLL_ACCOUNT} OWNER TO {_D};
ALTER FUNCTION {_STAFF_ENROLLABLE} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_RECOVERY_IDENTITY} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_SIGN_IN_METHODS} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_BEGIN} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_READ} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_FINALIZE} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_ENROLL_STAFF} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_RECOVER} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_QUEUE_BY_ADDRESS} OWNER TO request_engine_schema_owner;
ALTER FUNCTION request_engine.native_recovery_cooldown_active(
    text, timestamp with time zone, integer) OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_COMPLETE_NEW} OWNER TO request_engine_schema_owner;
ALTER FUNCTION {_COMPLETE_PASSWORD_NEW} OWNER TO request_engine_schema_owner;

REVOKE ALL ON FUNCTION {_ACCOUNT_PENDING} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_ENROLL_ACCOUNT} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_STAFF_ENROLLABLE} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_RECOVERY_IDENTITY} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_SIGN_IN_METHODS} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_BEGIN} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_READ} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_FINALIZE} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_ENROLL_STAFF} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_RECOVER} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_QUEUE_BY_ADDRESS} FROM PUBLIC;
REVOKE ALL ON FUNCTION request_engine.native_recovery_cooldown_active(
    text, timestamp with time zone, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION {_COMPLETE_NEW} FROM PUBLIC;
REVOKE ALL ON FUNCTION {_COMPLETE_PASSWORD_NEW} FROM PUBLIC;

-- Definer-to-definer edges: the ceremony opener checks the owner invitation through the
-- control definer; the control definer completes the ceremony through the internal writer.
GRANT EXECUTE ON FUNCTION {_ACCOUNT_PENDING} TO request_engine_schema_owner;
GRANT EXECUTE ON FUNCTION {_FINALIZE} TO {_D};

GRANT EXECUTE ON FUNCTION {_BEGIN} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_READ} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_RECOVERY_IDENTITY} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_SIGN_IN_METHODS} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_ENROLL_ACCOUNT} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_ENROLL_STAFF} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_RECOVER} TO request_engine_app;
GRANT EXECUTE ON FUNCTION {_QUEUE_BY_ADDRESS} TO request_engine_app;
DO $grants$
DECLARE
    v_grant record;
BEGIN
    FOR v_grant IN SELECT function_key, grantee FROM re_0049_function_grants LOOP
        EXECUTE format(
            'GRANT EXECUTE ON FUNCTION %s TO %I',
            CASE WHEN v_grant.function_key = 'complete' THEN '{_COMPLETE_NEW}'
                 ELSE '{_COMPLETE_PASSWORD_NEW}' END,
            v_grant.grantee);
    END LOOP;
END
$grants$;
"""


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (
        _SCHEMA,
        _PROOF_CHECKS,
        _CEREMONY,
        _ENROLLMENT,
        _RECOVERY,
        _COOLDOWN,
        _CREDENTIALED,
        _ACL,
    ):
        bind.exec_driver_sql(statement.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0049_passkey_first_enrollment is roll-forward only")
