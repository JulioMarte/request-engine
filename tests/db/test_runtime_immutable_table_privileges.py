from typing import Any, cast

import pytest
from psycopg import Connection

PgConnection = Connection[Any]
_TRUSTED_SCHEMAS = {
    "request_admin",
    "request_cmd",
    "request_engine",
    "request_platform",
    "request_read",
}
_TRUSTED_DEFINER_OWNERS = {
    "request_engine_discovery_definer",
    "request_engine_schema_owner",
}
_EXACT_DEFINER_OWNERS = {
    # Operator count projection is isolated behind a LOGIN-only monitor group.
    ("request_admin", "read_operator_metrics", ""): "request_operator_metrics_definer",
    # 0014 owner-only read projections need platform-plane RLS visibility.
    # Approval is signature-scoped, never blanket trust in the control definer.
    ("request_platform", "assert_owner_read_actor", ""): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_owners",
        "p_principal_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_owner_invitations",
        "p_invitation_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_control_definer",
    # 0017 supplies narrow FORCE-RLS receipt authority; 0019/0022 guard posture.
    (
        "request_platform",
        "provision_native_identity",
        "p_authority uuid, p_identity uuid, p_login text, p_credential uuid, "
        "p_verifier text, p_key text, p_intent text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "select_initial_controller_policy",
        "p_policy_key text",
    ): "request_platform_control_definer",
    # 0029 must inspect platform provenance as well as tenant subjects.
    # Pin this one trigger; do not authorize this owner for arbitrary functions.
    ("request_engine", "guard_authority_reference_tenant", ""): "request_platform_control_definer",
    (
        "request_platform",
        "read_principal_authority",
        "p_principal_id uuid",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_platform_organizations",
        "p_organization_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_definer",
    # 0006 (ADR 0021) account invitations: exact control-definer signatures only.
    (
        "request_platform",
        "create_account_invitation",
        "p_invitation_id uuid, p_token_digest bytea, p_token_fingerprint text, "
        "p_delivery_channel text, p_destination_email text, p_max_organizations integer, "
        "p_expires_at timestamp with time zone, p_provenance_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text, p_recipient_phone_e164 text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "record_account_invitation_delivery",
        "p_invitation_id uuid, p_delivery_status text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "revoke_account_invitation",
        "p_invitation_id uuid, p_expected_revision bigint, p_reason_code text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_account_invitations",
        "p_invitation_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_control_definer",
    # 0027 dual-consent adoption uses only these exact reviewed definer owners.
    (
        "request_platform",
        "apply_controller_policy_adoption",
        "p_request_id uuid, p_expected_revision bigint, p_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "list_controller_policy_adoptions",
        "p_after uuid, p_limit integer, p_request_id uuid",
    ): "request_platform_definer",
    (
        "request_platform",
        "review_controller_policy_adoption",
        "p_request_id uuid",
    ): "request_platform_control_definer",
    (
        "request_engine",
        "adopt_platform_owner_v4",
        "",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_provisioners",
        "p_principal_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_definer",
    (
        "request_platform",
        "establish_root",
        "p_intent_id uuid, p_token_digest bytea, p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_login_handle text, p_credential_id uuid, "
        "p_password_verifier text, p_principal_id uuid, p_binding_id uuid",
    ): "request_bootstrap_definer",
    (
        "request_platform",
        "provision_tenant_provisioner",
        "p_new_principal_id uuid, p_external_subject text, p_provenance_reference text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "provision_native_tenant_provisioner",
        "p_principal_id uuid, p_binding_id uuid, p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_provenance_reference text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "provision_native_recovery_operator",
        "p_principal_id uuid, p_binding_id uuid, p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_provenance_reference text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "provision_native_organization_root",
        "p_organization_id uuid, p_organization_key text, p_display_name text, "
        "p_organization_party_id uuid, p_controller_principal_id uuid, "
        "p_identity_authority_id uuid, p_native_identity_id uuid, p_provenance_reference text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "transition_native_platform_provisioner",
        "p_principal_id uuid, p_action text, p_expected_revision bigint, "
        "p_reason_code text, p_external_case_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "principal_is_effective_platform_controller",
        "p_principal_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_other_platform_controller",
        "p_excluded_principal_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_platform_identity_actor",
        "p_capability text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_platform_owner_actor",
        "p_capability text",
    ): "request_platform_control_definer",
    # 0065 atomic Instance claim surface.
    (
        "request_platform",
        "set_setup_pending_identity",
        "p_native_identity_id uuid, p_setup_session_id uuid, p_login_handle text, p_verifier text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_setup_pending_identity",
        "p_setup_session_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_claim_readiness",
        "p_setup_session_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_installation_claim",
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_installation_claim_intent_digest",
        "p_idempotency_key_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "finalize_instance_claim",
        "p_setup_session_id uuid, p_idempotency_key_digest text, p_intent_digest text, "
        "p_claim_provenance text, p_actor_authentication_method text, p_correlation_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "create_identity_recovery_case",
        "p_case_id uuid, p_target_native_identity_id uuid, p_reason_code text, "
        "p_evidence_reference text, p_delivery_destination_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "approve_identity_recovery_case",
        "p_case_id uuid, p_expected_revision bigint, p_reason_code text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "prepare_identity_recovery_issue",
        "p_case_id uuid, p_expected_revision bigint, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "issue_identity_recovery_case",
        "p_case_id uuid, p_expected_revision bigint, p_generation integer, "
        "p_recovery_id uuid, p_token_digest bytea, p_token_fingerprint text, "
        "p_proof_expires_at timestamp with time zone, p_ticket_id uuid, "
        "p_secret_reference text, p_secret_digest text, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "revoke_identity_recovery_case",
        "p_case_id uuid, p_expected_revision bigint, p_reason_code text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_identity_recovery_cases",
        "p_case_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_definer",
    (
        "request_platform",
        "claim_identity_recovery_delivery_tickets",
        "p_limit integer, p_lease_seconds integer",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "complete_identity_recovery_delivery_ticket",
        "p_ticket_id uuid, p_claim_token uuid, p_outcome text, p_error_class text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "retry_identity_recovery_delivery_ticket",
        "p_ticket_id uuid, p_claim_token uuid, p_delay_seconds integer, p_error_class text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "renew_identity_recovery_delivery_ticket_lease",
        "p_ticket_id uuid, p_claim_token uuid, p_extension_seconds integer",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_native_identity_profiles",
        "p_identity_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_native_identities",
        "p_identity_id uuid, p_after uuid, p_limit integer",
    ): "request_platform_definer",
    (
        "request_platform",
        "disable_native_identity",
        "p_native_identity_id uuid, p_expected_revision bigint, p_reason_code text, "
        "p_external_case_reference text, p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "grant_platform_owner_v2_capabilities_on_claim",
        "",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "native_identity_ready_for_platform_owner",
        "p_identity_authority_id uuid, p_native_identity_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "principal_is_effective_platform_owner",
        "p_principal_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_other_platform_owner",
        "p_excluded_principal_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "provision_native_platform_owner",
        "p_principal_id uuid, p_binding_id uuid, p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_provenance_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "transition_native_platform_owner",
        "p_principal_id uuid, p_action text, p_expected_revision bigint, "
        "p_reason_code text, p_external_case_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "create_platform_owner_invitation",
        "p_invitation_id uuid, p_token_digest bytea, p_token_fingerprint text, "
        "p_expires_at timestamp with time zone, p_provenance_reference text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "enroll_platform_owner_invitation",
        "p_token_digest bytea, p_native_identity_id uuid, p_credential_id uuid, "
        "p_login_handle text, p_password_verifier text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "activate_platform_owner_invitation",
        "p_invitation_id uuid, p_principal_id uuid, p_binding_id uuid, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "revoke_platform_owner_invitation",
        "p_invitation_id uuid, p_reason_code text, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_platform_has_controller",
        "",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_instance",
        "",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "create_setup_session",
        "p_session_id uuid, p_token_digest bytea, p_token_fingerprint text, "
        "p_mode text, p_ttl_seconds integer",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_setup_session",
        "p_token_digest bytea",
    ): "request_platform_control_definer",
    (
        "request_engine",
        "adopt_platform_owner_v3",
        "",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "assert_platform_configuration_actor",
        "p_capability text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_configuration_revisions",
        "p_configuration_kind text",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_platform_secret_binding",
        "p_binding_id uuid",
    ): "request_platform_definer",
    (
        "request_platform",
        "stage_platform_configuration",
        "p_configuration_kind text, p_provider_kind text, p_configuration jsonb, "
        "p_secret_binding_id uuid, p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "validate_platform_configuration",
        "p_configuration_kind text, p_revision bigint, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "activate_platform_configuration",
        "p_configuration_kind text, p_revision bigint, p_expected_active_revision bigint, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "disable_platform_configuration",
        "p_configuration_kind text, p_revision bigint, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "record_platform_secret_binding",
        "p_purpose text, p_backend text, p_secret_id uuid, p_backend_version integer, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "commit_platform_secret_rotation",
        "p_binding_id uuid, p_expected_revision bigint, p_expected_backend_version integer, "
        "p_new_backend_version integer, p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "revoke_platform_secret_binding",
        "p_binding_id uuid, p_expected_revision bigint, p_expected_backend_version integer, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "prepare_platform_secret_mutation",
        "p_operation_kind text, p_purpose text, p_backend text, p_binding_id uuid, "
        "p_expected_binding_revision bigint, p_expected_backend_version integer, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "mark_platform_secret_backend_applied",
        "p_operation_id uuid, p_applied_backend_version integer",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "commit_platform_secret_mutation",
        "p_operation_id uuid",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "resolve_platform_provider_secret",
        "p_binding_id uuid, p_capability_key text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_platform_provider_candidate",
        "p_configuration_kind text, p_revision bigint, p_capability_key text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "validate_platform_configuration_provider",
        "p_configuration_kind text, p_revision bigint, p_expected_binding_revision bigint, "
        "p_expected_backend_version integer, p_idempotency_key_digest text, "
        "p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "record_platform_provider_test",
        "p_configuration_kind text, p_revision bigint, p_expected_binding_revision bigint, "
        "p_expected_backend_version integer, p_outcome text, p_detail_code text, "
        "p_idempotency_key_digest text, p_intent_digest text",
    ): "request_platform_control_definer",
    (
        "request_platform",
        "read_active_platform_runtime_configuration",
        "p_configuration_kind text",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_active_appointment_option_signing_keyring",
        "",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_platform_runtime_configuration_revision",
        "p_configuration_kind text, p_revision bigint",
    ): "request_platform_definer",
    (
        "request_platform",
        "read_platform_readiness",
        "",
    ): "request_platform_definer",
}
_COLUMN_UPDATE_AUTHORITY = {
    "operational_recovery_executions": {
        "communication_task_id",
        "completed_at",
        "failure_code",
        "resulting_reservation_revision",
        "status",
    },
    "queue_entry_recall_holds": {"release_kind", "released_at"},
    "queue_entry_skips": {"consumed_at", "consumed_by_entry_id"},
}


@pytest.mark.postgres
def test_app_has_no_update_privilege_on_immutable_tables(
    admin_conn: PgConnection,
) -> None:
    rows = admin_conn.execute(
        """
        SELECT c.relname
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_proc p ON p.oid = t.tgfoid
        JOIN pg_namespace pn ON pn.oid = p.pronamespace
        WHERE NOT t.tgisinternal
          AND n.nspname = 'request_engine'
          AND pn.nspname = 'request_engine'
          AND p.proname = 'reject_immutable_mutation'
          AND has_table_privilege('request_engine_app', c.oid, 'UPDATE')
        ORDER BY c.relname
        """
    ).fetchall()

    assert rows == []


@pytest.mark.postgres
def test_app_update_authority_is_column_scoped(admin_conn: PgConnection) -> None:
    for table, expected_columns in _COLUMN_UPDATE_AUTHORITY.items():
        table_ref = f"request_engine.{table}"
        has_table_update = admin_conn.execute(
            "SELECT has_table_privilege('request_engine_app', %s, 'UPDATE')",
            (table_ref,),
        ).fetchone()
        assert has_table_update == (False,)

        actual_columns = {
            str(row[0])
            for row in admin_conn.execute(
                """
                SELECT a.attname
                FROM pg_attribute a
                WHERE a.attrelid = %s::regclass
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                  AND has_column_privilege(
                      'request_engine_app', a.attrelid, a.attnum, 'UPDATE'
                  )
                ORDER BY a.attname
                """,
                (table_ref,),
            ).fetchall()
        }
        assert actual_columns == expected_columns


@pytest.mark.postgres
def test_security_definers_are_closed_across_all_runtime_schemas(
    admin_conn: PgConnection,
) -> None:
    rows = admin_conn.execute(
        """
        SELECT n.nspname,
               p.proname,
               pg_get_function_identity_arguments(p.oid),
               pg_get_userbyid(p.proowner),
               p.proconfig,
               EXISTS (
                   SELECT 1
                   FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) acl
                   WHERE acl.grantee = 0
                     AND acl.privilege_type = 'EXECUTE'
               ) AS public_execute
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = ANY(%s)
          AND p.prosecdef
        ORDER BY n.nspname, p.proname, p.oid
        """,
        (sorted(_TRUSTED_SCHEMAS),),
    ).fetchall()

    violations: list[str] = []
    for (
        schema_value,
        name_value,
        arguments_value,
        owner_value,
        config_value,
        public_value,
    ) in rows:
        schema = str(schema_value)
        name = str(name_value)
        arguments = str(arguments_value)
        owner = str(owner_value)
        configuration = cast(list[str] | None, config_value)
        public_execute = bool(public_value)
        function_name = f"{schema}.{name}({arguments})"
        exact_owner = _EXACT_DEFINER_OWNERS.get((schema, name, arguments))

        if exact_owner is not None:
            if owner != exact_owner:
                violations.append(f"{function_name}: owner={owner}, expected={exact_owner}")
        elif owner not in _TRUSTED_DEFINER_OWNERS:
            violations.append(f"{function_name}: owner={owner}")
        if public_execute:
            violations.append(f"{function_name}: PUBLIC EXECUTE")

        settings = configuration or []
        paths = [item for item in settings if item.startswith("search_path=")]
        if len(paths) != 1:
            violations.append(f"{function_name}: search_path settings={paths!r}")
            continue
        schemas = [item.strip() for item in paths[0].split("=", 1)[1].split(",")]
        trusted_middle = set(schemas[1:-1]).issubset(_TRUSTED_SCHEMAS)
        if schemas[0] != "pg_catalog" or schemas[-1] != "pg_temp" or not trusted_middle:
            violations.append(f"{function_name}: search_path={schemas!r}")

    assert violations == []


@pytest.mark.postgres
def test_native_provision_authentication_helpers_have_no_runtime_or_public_execution(
    admin_conn: PgConnection,
) -> None:
    for function in (
        "request_auth.lock_accepted_native_credential(uuid,uuid)",
        "request_auth.lock_accepted_native_session(uuid,uuid)",
    ):
        row = admin_conn.execute(
            "SELECT pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig "
            "FROM pg_proc p WHERE p.oid=%s::regprocedure",
            (function,),
        ).fetchone()
        assert row == (
            "request_engine_schema_owner",
            True,
            ["search_path=pg_catalog, request_engine, pg_temp"],
        )
        executors = admin_conn.execute(
            "SELECT CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE r.rolname END "
            "FROM pg_proc p CROSS JOIN LATERAL "
            "aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a "
            "LEFT JOIN pg_roles r ON r.oid=a.grantee "
            "WHERE p.oid=%s::regprocedure AND a.privilege_type='EXECUTE' ORDER BY 1",
            (function,),
        ).fetchall()
        assert executors == [
            ("request_engine_schema_owner",),
            ("request_platform_control_definer",),
        ]
        assert admin_conn.execute(
            "SELECT has_function_privilege('request_engine_app',%s,'EXECUTE'),"
            "has_function_privilege('request_platform_control',%s,'EXECUTE')",
            (function, function),
        ).fetchone() == (False, False)


@pytest.mark.postgres
def test_unknown_control_definer_function_is_still_rejected(admin_conn: PgConnection) -> None:
    # Transaction rollback leaves no probe function or privilege behind.
    with (
        pytest.raises(AssertionError, match="unapproved_control_owner_probe"),
        admin_conn.transaction(),
    ):
        admin_conn.execute(
            "CREATE FUNCTION request_platform.unapproved_control_owner_probe() "
            "RETURNS integer LANGUAGE sql SECURITY DEFINER "
            "SET search_path=pg_catalog,request_engine,pg_temp AS 'SELECT 1'"
        )
        admin_conn.execute(
            "ALTER FUNCTION request_platform.unapproved_control_owner_probe() "
            "OWNER TO request_platform_control_definer"
        )
        admin_conn.execute(
            "REVOKE ALL ON FUNCTION request_platform.unapproved_control_owner_probe() FROM PUBLIC"
        )
        test_security_definers_are_closed_across_all_runtime_schemas(admin_conn)
