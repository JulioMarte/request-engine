"""Optional password created from a recent passkey session (ADR 0028).

Owner decision (2026-11-15): signing in stays passkey-first with the WhatsApp code (ADR 0027),
but a password must remain an option. Identities created by passkey-first enrollment
(ADR 0026) have no password and ``rotate_native_password`` needs the current one, so there
was no way to add it.

* ``request_auth.set_native_password_from_session``: creates the FIRST active password of the
  session's identity. Only a session whose last proof is a recent (five minutes),
  user-verified passkey may do it: phishing-resistant assurance, not recovery-derived, not
  out-of-band, freshness-eligible (``native_session_freshness_eligible``: never a passkey that
  is still cooling down), active, unexpired, of the current session epoch, and the identity
  not ``recovery_restricted``. A WhatsApp-code session or a password session never qualifies,
  so whoever takes over the WhatsApp number cannot plant a persistent password. An identity
  that already has an active password answers ``password_already_set`` (changing it stays
  ``rotate_native_password``). Other sessions are NOT revoked: adding a credential does not
  take access away.
* ``native_credential_facts`` (private, global, append-only): ``password_added`` with the
  session that added it. The verifier is never copied there.
* ``native_auth_whatsapp_deliveries`` gains ``native_credential_id`` and the purpose
  ``auth.password_added`` (render values ``added_at`` only; no secret), queued to
  +<login_handle> when the handle is 8-15 digits, like ``auth.passkey_added``.

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (native identity credentials).
* Guarantees: new INV-NATIVE-PASSWORD-SET-001; INV-SIGN-IN-CODE-SESSION-001 extended (a code
  session cannot add a password); INV-CONTROLLER-CONTINUITY-001 unchanged.
* Change class: CONTROLLED additive (one private table, one nullable column, one function)
  plus CHECK replacements on ``native_auth_whatsapp_deliveries`` that keep every existing row
  valid (existing rows have ``native_credential_id`` NULL). No backfill.
* Locks: authority (SHARE) -> identity (FOR UPDATE) -> session (FOR SHARE) -> credential
  insert -> fact insert -> delivery insert. Same root as ``rotate_native_password``.
* Concurrency: two simultaneous calls serialize on the identity row; the loser sees the
  winner's active password and answers ``password_already_set``. The partial unique index
  ``native_credentials_one_active_password_uq`` remains the structural backstop.
* Tenant/RLS: global private table, no runtime table grants; access through the definer only.
* Roll-forward only.
* Falsification: tests/e2e/test_native_password_set_http.py (HTTP, definer backstop,
  two-connection race).
"""

from alembic import op

revision: str = "0051_native_password_set"
down_revision: str | None = "0050_whatsapp_sign_in_code"
branch_labels: str | None = None
depends_on: str | None = None

_SET = "request_auth.set_native_password_from_session(uuid, uuid, text)"

_SCHEMA = r"""
CREATE TABLE request_engine.native_credential_facts (
    id uuid DEFAULT gen_random_uuid() NOT NULL PRIMARY KEY,
    native_identity_id uuid NOT NULL REFERENCES request_engine.native_identities(id),
    native_credential_id uuid NOT NULL REFERENCES request_engine.native_credentials(id),
    event_kind text NOT NULL,
    session_id uuid NOT NULL REFERENCES request_engine.native_sessions(id),
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT native_credential_facts_kind_check CHECK (event_kind = 'password_added')
);
CREATE INDEX native_credential_facts_identity_idx
    ON request_engine.native_credential_facts (native_identity_id, created_at);
CREATE TRIGGER native_credential_facts_append_only
    BEFORE DELETE OR UPDATE ON request_engine.native_credential_facts
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_immutable_mutation();
ALTER TABLE request_engine.native_credential_facts OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.native_credential_facts FROM PUBLIC;

ALTER TABLE request_engine.native_auth_whatsapp_deliveries
    ADD COLUMN native_credential_id uuid REFERENCES request_engine.native_credentials(id);
ALTER TABLE request_engine.native_auth_whatsapp_deliveries
    DROP CONSTRAINT native_auth_whatsapp_deliveries_purpose_check,
    DROP CONSTRAINT native_auth_whatsapp_deliveries_subject_check;
ALTER TABLE request_engine.native_auth_whatsapp_deliveries
    ADD CONSTRAINT native_auth_whatsapp_deliveries_purpose_check
        CHECK (purpose IN ('auth.sign_in_code', 'auth.passkey_added', 'auth.password_added')),
    ADD CONSTRAINT native_auth_whatsapp_deliveries_subject_check
        CHECK (
            (purpose = 'auth.sign_in_code' AND challenge_id IS NOT NULL
             AND webauthn_credential_id IS NULL AND native_credential_id IS NULL)
            OR (purpose = 'auth.passkey_added' AND challenge_id IS NULL
                AND webauthn_credential_id IS NOT NULL AND native_credential_id IS NULL)
            OR (purpose = 'auth.password_added' AND challenge_id IS NULL
                AND webauthn_credential_id IS NULL AND native_credential_id IS NOT NULL)
        );
"""

_FUNCTION = r"""
-- Create the first password of the session's identity. Outcomes:
--   'set'                   the password is active; fact and WhatsApp notice written
--   'password_already_set'  the identity already has an active password (nothing written)
--   'recovery_restricted'   the identity is inside an unfinished account recovery
--   'not_recent_passkey'    the session's last proof is not a recent user-verified passkey
--   'session_invalid'       unknown, revoked, expired or stale-epoch session, inactive
--                           identity or authority, or invalid arguments
CREATE FUNCTION request_auth.set_native_password_from_session(
    p_session_id uuid, p_credential_id uuid, p_verifier text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine'
AS $function$
DECLARE
    v_session request_engine.native_sessions%ROWTYPE;
    v_identity request_engine.native_identities%ROWTYPE;
    v_now timestamptz := clock_timestamp();
BEGIN
    IF p_session_id IS NULL OR p_credential_id IS NULL OR p_verifier IS NULL THEN
        RETURN 'session_invalid';
    END IF;

    SELECT s.* INTO v_session
      FROM request_engine.native_sessions AS s
     WHERE s.id = p_session_id;
    IF NOT FOUND THEN
        RETURN 'session_invalid';
    END IF;

    -- Authority is locked before identity; SHARE conflicts with status UPDATE.
    PERFORM 1
      FROM request_engine.identity_authorities AS authority
      JOIN request_engine.native_identities AS native_identity
        ON native_identity.identity_authority_id = authority.id
     WHERE native_identity.id = v_session.native_identity_id
       AND authority.kind = 'native' AND authority.status = 'active'
     FOR SHARE OF authority;
    IF NOT FOUND THEN
        RETURN 'session_invalid';
    END IF;

    SELECT i.* INTO v_identity
      FROM request_engine.native_identities AS i
     WHERE i.id = v_session.native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_identity.status <> 'active' THEN
        RETURN 'session_invalid';
    END IF;

    SELECT s.* INTO v_session
      FROM request_engine.native_sessions AS s
     WHERE s.id = p_session_id
     FOR SHARE;
    IF NOT FOUND OR v_session.native_identity_id <> v_identity.id
       OR v_session.status <> 'active' OR v_session.expires_at <= v_now
       OR v_session.session_epoch <> v_identity.session_epoch
    THEN
        RETURN 'session_invalid';
    END IF;

    IF EXISTS (
        SELECT 1 FROM request_engine.native_identity_recovery_state AS rs
         WHERE rs.native_identity_id = v_identity.id AND rs.state = 'recovery_restricted')
    THEN
        RETURN 'recovery_restricted';
    END IF;

    -- A recent, user-verified passkey proof that may count as recent at all. A WhatsApp
    -- code (out_of_band), a password, a recovery proof or a cooling passkey never does.
    IF NOT ('webauthn' = ANY(v_session.authentication_methods))
       OR NOT v_session.user_verified
       OR v_session.recovery_derived
       OR v_session.authentication_assurance <> 'phishing_resistant'
       OR v_session.last_authenticated_at IS NULL
       OR v_session.last_authenticated_at > v_now
       OR v_session.last_authenticated_at <= v_now - interval '5 minutes'
       OR NOT request_auth.native_session_freshness_eligible(v_session.id)
    THEN
        RETURN 'not_recent_passkey';
    END IF;

    IF EXISTS (
        SELECT 1 FROM request_engine.native_credentials AS c
         WHERE c.native_identity_id = v_identity.id AND c.kind = 'password'
           AND c.status = 'active')
    THEN
        RETURN 'password_already_set';
    END IF;

    INSERT INTO request_engine.native_credentials (id, native_identity_id, verifier)
    VALUES (p_credential_id, v_identity.id, p_verifier);
    INSERT INTO request_engine.native_credential_facts (
        native_identity_id, native_credential_id, event_kind, session_id
    ) VALUES (v_identity.id, p_credential_id, 'password_added', v_session.id);

    IF v_identity.login_handle ~ '^[0-9]{8,15}$' THEN
        INSERT INTO request_engine.native_auth_whatsapp_deliveries (
            id, native_identity_id, purpose, native_credential_id, destination,
            render_values, deliver_before
        ) VALUES (
            uuidv7(), v_identity.id, 'auth.password_added', p_credential_id,
            '+' || v_identity.login_handle,
            jsonb_build_object(
                'added_at', to_char(v_now AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')),
            v_now + interval '24 hours'
        );
    END IF;
    RETURN 'set';
END
$function$;

ALTER FUNCTION {set_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {set_fn} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {set_fn} TO request_engine_app;
""".replace("{set_fn}", _SET)


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (_SCHEMA, _FUNCTION):
        bind.exec_driver_sql(statement.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0051_native_password_set is roll-forward only")
