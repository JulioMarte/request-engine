"""Optional login email: a second name for password sign-in (ADR 0029).

Owner decision (2026-11-15): account setup goes back to «email and password» first, then the
passkey, then more devices. The login handle does NOT change: the WhatsApp sign-in code
(ADR 0027) needs the phone-digit handle, and ``/alta`` and ``/unirme`` accounts use it. A native
identity may instead carry one optional, unique **login email** that ``POST
/auth/native/sessions`` (and password rotation) accept in place of the handle. It is not
verified (no mail server in this product) and never a recovery factor.

* ``native_login_emails`` (private, global): at most one alias per identity
  (``native_identity_id`` primary key) and one identity per alias (``UNIQUE (login_email)``).
  The alias is already trimmed and case-folded by Python; the CHECK is the structural shape
  backstop (one ``@``, non-empty local part, a dot in the domain, no whitespace or control
  characters, at most 254 characters).
* ``native_login_email_facts`` (private, global, append-only): ``login_email_set`` with the
  source (``identity_enrollment``, ``invitation_enrollment`` or ``password_set``) and, for
  ``password_set``, the session that added the first password.
* ``request_auth.attach_native_login_email(identity, email, source)``: attaches the alias only
  in the SAME transaction (or a subtransaction of it, checked by
  ``request_auth.native_written_in_current_transaction(xmin)``) that created the identity
  (enrollments) or that created its first password from a recent passkey (``password_set``:
  a ``password_added`` fact written by ``set_native_password_from_session`` in this
  transaction). The caller cannot attach an
  alias to an arbitrary existing identity. Outcomes: ``attached``, ``unavailable`` (another
  identity has it as alias or as login handle), ``not_allowed`` (Platform Owner / any
  identity bound to a platform principal), ``invalid``. The caller rolls the whole
  transaction back on anything but ``attached``.
* ``request_auth.read_native_password_credential_for_sign_in(authority, name)``: same columns
  as ``read_native_password_credential``; resolves ``name`` as an exact login handle first and
  only when no identity has that handle, as a login email. Platform-bound identities are never
  resolved by email. ``read_native_password_credential`` (recovery issuance, link proofs) is
  unchanged and stays handle-only.
* ``native_identities`` trigger ``native_identities_login_name_disjoint``: a login handle that
  contains ``@`` and equals somebody's login email is refused with ``unique_violation``
  (enrollment answers its usual «handle unavailable»), so a handle can never shadow an alias.
  Both sides serialize on the same transaction advisory lock of the name.
* ``request_auth.read_native_login_email(identity)``: the alias or NULL (recovery-readiness).

Schema-change checklist (migrations/AGENTS.md):

* Business owner: platform/security (native identity sign-in names).
* Guarantees: new INV-NATIVE-LOGIN-EMAIL-001; INV-NATIVE-PASSWORD-SET-001 and
  INV-SIGN-IN-CODE-SESSION-001 unchanged (the alias never reaches the code or passkey paths).
* Change class: CONTROLLED additive (two private tables, four functions, one trigger). No
  backfill: every existing identity simply has no alias.
* Locks: identity row (FOR UPDATE) -> advisory xact lock on the name -> alias insert -> fact
  insert. The handle trigger takes the same advisory lock before checking aliases.
* Concurrency: two identities claiming one alias serialize on the advisory lock and the
  UNIQUE constraint; the loser answers ``unavailable`` and its transaction (identity,
  invitation acceptance, entitlement or password) rolls back.
* Tenant/RLS: global private tables, no runtime table grants; definer access only.
* Roll-forward only.
* Falsification: tests/e2e/test_native_login_email_http.py.
"""

from alembic import op

revision: str = "0052_native_login_email"
down_revision: str | None = "0051_native_password_set"
branch_labels: str | None = None
depends_on: str | None = None

_ATTACH = "request_auth.attach_native_login_email(uuid, text, text)"
_READ_SIGN_IN = "request_auth.read_native_password_credential_for_sign_in(uuid, text)"
_READ_EMAIL = "request_auth.read_native_login_email(uuid)"
_GUARD = "request_engine.guard_native_login_name_disjoint()"
_WRITTEN_HERE = "request_auth.native_written_in_current_transaction(xid)"

# One shape for the CHECK, the attach function and the sign-in read.
_SHAPE = r"'^[^@[:space:][:cntrl:]]+@[^@[:space:][:cntrl:]]*[.][^@[:space:][:cntrl:]]*$'"

_SCHEMA = r"""
CREATE TABLE request_engine.native_login_emails (
    native_identity_id uuid NOT NULL PRIMARY KEY
        REFERENCES request_engine.native_identities(id),
    login_email text NOT NULL,
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT native_login_emails_email_uq UNIQUE (login_email),
    CONSTRAINT native_login_emails_shape_check CHECK (
        login_email = btrim(login_email)
        AND length(login_email) BETWEEN 3 AND 254
        AND login_email ~ {shape}
    )
);
ALTER TABLE request_engine.native_login_emails OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.native_login_emails FROM PUBLIC;

CREATE TABLE request_engine.native_login_email_facts (
    id uuid DEFAULT gen_random_uuid() NOT NULL PRIMARY KEY,
    native_identity_id uuid NOT NULL REFERENCES request_engine.native_identities(id),
    event_kind text NOT NULL,
    login_email text NOT NULL,
    source text NOT NULL,
    session_id uuid REFERENCES request_engine.native_sessions(id),
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT native_login_email_facts_kind_check CHECK (event_kind = 'login_email_set'),
    CONSTRAINT native_login_email_facts_source_check
        CHECK (source IN ('identity_enrollment', 'invitation_enrollment', 'password_set')),
    CONSTRAINT native_login_email_facts_session_check
        CHECK ((source = 'password_set') = (session_id IS NOT NULL))
);
CREATE INDEX native_login_email_facts_identity_idx
    ON request_engine.native_login_email_facts (native_identity_id, created_at);
CREATE TRIGGER native_login_email_facts_append_only
    BEFORE DELETE OR UPDATE ON request_engine.native_login_email_facts
    FOR EACH ROW EXECUTE FUNCTION request_engine.reject_immutable_mutation();
ALTER TABLE request_engine.native_login_email_facts OWNER TO request_engine_schema_owner;
REVOKE ALL ON TABLE request_engine.native_login_email_facts FROM PUBLIC;
""".replace("{shape}", _SHAPE)

_FUNCTIONS = (
    r"""
-- A login handle never shadows somebody's login email (handles resolve first at sign-in).
CREATE FUNCTION request_engine.guard_native_login_name_disjoint() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine', 'pg_temp'
AS $function$
BEGIN
    IF position('@' IN NEW.login_handle) > 0 THEN
        PERFORM pg_advisory_xact_lock(
            hashtextextended('request_engine.native_login_name:' || NEW.login_handle, 0));
        IF EXISTS (
            SELECT 1 FROM request_engine.native_login_emails AS alias
             WHERE alias.login_email = NEW.login_handle
               AND alias.native_identity_id <> NEW.id)
        THEN
            RAISE EXCEPTION 'native login handle is already used as a login email'
                USING ERRCODE = '23505';
        END IF;
    END IF;
    RETURN NEW;
END
$function$;
ALTER FUNCTION {guard_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {guard_fn} FROM PUBLIC;

-- True when a visible row version (its xmin) was written by the current transaction or one
-- of its subtransactions (definers with EXCEPTION blocks insert from a subtransaction).
-- Another transaction's uncommitted row is never visible, so a visible 'in progress' xmin
-- is ours (pg_xact_status reports TransactionIdIsCurrentTransactionId as 'in progress').
-- The 32-bit xmin is widened against the current top-level xid (our subtransactions come
-- after it); a widened xid in the future belongs to an old row and is not ours.
CREATE FUNCTION request_auth.native_written_in_current_transaction(p_xmin xid)
RETURNS boolean
LANGUAGE plpgsql
SET search_path TO 'pg_catalog'
AS $function$
DECLARE
    v_top bigint;
    v_full bigint;
BEGIN
    IF p_xmin IS NULL THEN
        RETURN false;
    END IF;
    v_top := pg_current_xact_id()::text::bigint;
    v_full := v_top
        + ((p_xmin::text::bigint - (v_top % 4294967296) + 4294967296) % 4294967296);
    RETURN pg_xact_status(v_full::text::xid8) = 'in progress';
EXCEPTION
    WHEN invalid_parameter_value THEN
        -- an old row whose widened xid lands in the future: not ours
        RETURN false;
END
$function$;
ALTER FUNCTION {written_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {written_fn} FROM PUBLIC;

CREATE TRIGGER native_identities_login_name_disjoint
    BEFORE INSERT OR UPDATE OF login_handle ON request_engine.native_identities
    FOR EACH ROW EXECUTE FUNCTION request_engine.guard_native_login_name_disjoint();

-- Attach the optional login email in the transaction that created the identity or its
-- first password. Outcomes: 'attached', 'unavailable', 'not_allowed', 'invalid'.
CREATE FUNCTION request_auth.attach_native_login_email(
    p_native_identity_id uuid, p_login_email text, p_source text
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine'
AS $function$
DECLARE
    v_identity request_engine.native_identities%ROWTYPE;
    v_created_here boolean;
    v_session_id uuid;
    v_existing text;
BEGIN
    IF p_native_identity_id IS NULL OR p_login_email IS NULL OR p_source IS NULL
       OR p_source NOT IN ('identity_enrollment', 'invitation_enrollment', 'password_set')
       OR p_login_email <> btrim(p_login_email)
       OR length(p_login_email) NOT BETWEEN 3 AND 254
       OR p_login_email !~ {shape}
    THEN
        RETURN 'invalid';
    END IF;

    SELECT i.* INTO v_identity
      FROM request_engine.native_identities AS i
     WHERE i.id = p_native_identity_id
     FOR UPDATE;
    IF NOT FOUND OR v_identity.status <> 'active' THEN
        RETURN 'invalid';
    END IF;

    -- Only in the transaction that created the identity, or its first password from a
    -- recent passkey (set_native_password_from_session's password_added fact).
    IF p_source = 'password_set' THEN
        SELECT f.session_id INTO v_session_id
          FROM request_engine.native_credential_facts AS f
         WHERE f.native_identity_id = v_identity.id
           AND f.event_kind = 'password_added'
           AND request_auth.native_written_in_current_transaction(f.xmin)
         ORDER BY f.created_at DESC
         LIMIT 1;
        IF v_session_id IS NULL THEN
            RETURN 'invalid';
        END IF;
    ELSE
        SELECT request_auth.native_written_in_current_transaction(i.xmin) INTO v_created_here
          FROM request_engine.native_identities AS i
         WHERE i.id = v_identity.id;
        IF NOT coalesce(v_created_here, false) THEN
            RETURN 'invalid';
        END IF;
    END IF;

    IF request_auth.native_identity_has_platform_binding(v_identity.id) THEN
        RETURN 'not_allowed';
    END IF;

    SELECT alias.login_email INTO v_existing
      FROM request_engine.native_login_emails AS alias
     WHERE alias.native_identity_id = v_identity.id;
    IF FOUND THEN
        RETURN CASE WHEN v_existing = p_login_email THEN 'attached' ELSE 'unavailable' END;
    END IF;

    PERFORM pg_advisory_xact_lock(
        hashtextextended('request_engine.native_login_name:' || p_login_email, 0));
    IF EXISTS (
        SELECT 1 FROM request_engine.native_identities AS other
         WHERE other.login_handle = p_login_email AND other.id <> v_identity.id)
    THEN
        RETURN 'unavailable';
    END IF;
    INSERT INTO request_engine.native_login_emails (native_identity_id, login_email)
    VALUES (v_identity.id, p_login_email)
    ON CONFLICT (login_email) DO NOTHING;
    IF NOT FOUND THEN
        RETURN 'unavailable';
    END IF;
    INSERT INTO request_engine.native_login_email_facts (
        native_identity_id, event_kind, login_email, source, session_id
    ) VALUES (
        v_identity.id, 'login_email_set', p_login_email, p_source,
        CASE WHEN p_source = 'password_set' THEN v_session_id END
    );
    RETURN 'attached';
END
$function$;
ALTER FUNCTION {attach_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {attach_fn} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {attach_fn} TO request_engine_app;

-- Password sign-in by login handle, or by login email when no identity has that handle.
CREATE FUNCTION request_auth.read_native_password_credential_for_sign_in(
    p_identity_authority_id uuid, p_sign_in_name text
) RETURNS TABLE(
    native_identity_id uuid, credential_id uuid, verifier text, identity_status text,
    credential_status text, session_epoch bigint, identity_revision bigint,
    credential_revision bigint
)
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine'
AS $function$
    WITH by_handle AS (
        SELECT h.id
          FROM request_engine.native_identities AS h
         WHERE h.identity_authority_id = p_identity_authority_id
           AND h.login_handle = p_sign_in_name
    ), resolved AS (
        SELECT id FROM by_handle
        UNION ALL
        SELECT alias.native_identity_id
          FROM request_engine.native_login_emails AS alias
          JOIN request_engine.native_identities AS e
            ON e.id = alias.native_identity_id
         WHERE NOT EXISTS (SELECT 1 FROM by_handle)
           AND alias.login_email = p_sign_in_name
           AND e.identity_authority_id = p_identity_authority_id
           AND NOT request_auth.native_identity_has_platform_binding(e.id)
    )
    SELECT i.id, c.id, c.verifier, i.status, c.status, i.session_epoch, i.revision,
           c.revision
      FROM resolved
      JOIN request_engine.native_identities AS i ON i.id = resolved.id
      JOIN request_engine.native_credentials AS c
        ON c.native_identity_id = i.id AND c.kind = 'password' AND c.status = 'active'
      JOIN request_engine.identity_authorities AS authority
        ON authority.id = i.identity_authority_id
       AND authority.kind = 'native' AND authority.status = 'active'
$function$;
ALTER FUNCTION {read_sign_in_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {read_sign_in_fn} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {read_sign_in_fn} TO request_engine_app;

CREATE FUNCTION request_auth.read_native_login_email(p_native_identity_id uuid)
RETURNS text
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path TO 'pg_catalog', 'request_engine'
AS $function$
    SELECT alias.login_email
      FROM request_engine.native_login_emails AS alias
     WHERE alias.native_identity_id = p_native_identity_id
$function$;
ALTER FUNCTION {read_email_fn} OWNER TO request_engine_schema_owner;
REVOKE ALL ON FUNCTION {read_email_fn} FROM PUBLIC;
GRANT EXECUTE ON FUNCTION {read_email_fn} TO request_engine_app;
""".replace("{shape}", _SHAPE)
    .replace("{guard_fn}", _GUARD)
    .replace("{written_fn}", _WRITTEN_HERE)
    .replace("{attach_fn}", _ATTACH)
    .replace("{read_sign_in_fn}", _READ_SIGN_IN)
    .replace("{read_email_fn}", _READ_EMAIL)
)


def upgrade() -> None:
    bind = op.get_bind()
    for statement in (_SCHEMA, _FUNCTIONS):
        bind.exec_driver_sql(statement.replace("%", "%%"))


def downgrade() -> None:
    raise NotImplementedError("0052_native_login_email is roll-forward only")
