# Reviewed executable authority surface of the request_engine_app runtime role,
# in the ``schema.function(identity_arguments)`` form. Every entry is introduced
# by an accepted, reviewed migration grant; this inventory changes only together
# with a reviewed grant and evidence for the authority being added or removed.
# Trigger functions carry no caller-facing EXECUTE grant by design.

_PASSKEY_ENROLLMENT_TAIL = (
    "p_enrollment_id uuid, "
    "p_handle_digest bytea, "
    "p_challenge_digest bytea, "
    "p_credential_row_id uuid, "
    "p_credential_id_bytes bytea, "
    "p_public_key bytea, "
    "p_sign_count bigint, "
    "p_aaguid text, "
    "p_backup_eligible boolean, "
    "p_backup_state boolean, "
    "p_user_verified boolean, "
    "p_rp_id text, "
    "p_friendly_name text, "
    "p_session_id uuid, "
    "p_session_token_digest bytea, "
    "p_session_token_fingerprint text, "
    "p_session_expires_at timestamp with time zone)"
)

REVIEWED_APP_EXECUTE_ALLOWLIST = {
    # 0052 (ADR 0029): optional login email, attached only in the transaction that created
    # the identity or its first password; password sign-in by handle, then login email;
    # the alias for recovery-readiness.
    (
        "request_auth.attach_native_login_email(p_native_identity_id uuid, "
        "p_login_email text, p_source text)"
    ),
    (
        "request_auth.read_native_password_credential_for_sign_in("
        "p_identity_authority_id uuid, p_sign_in_name text)"
    ),
    "request_auth.read_native_login_email(p_native_identity_id uuid)",
    # 0051 (ADR 0028): the first password of a passkey-only identity, only from a recent
    # user-verified passkey session (never a code, password or recovery session).
    (
        "request_auth.set_native_password_from_session(p_session_id uuid, "
        "p_credential_id uuid, p_verifier text)"
    ),
    # 0050 (ADR 0027): neutral WhatsApp sign-in code start, its redemption into an
    # out-of-band session (HMAC digest only, failures committed) and the session-bound
    # passkey registration that applies the code-session cool-down.
    (
        "request_auth.start_native_sign_in_code(p_identity_authority_id uuid, "
        "p_login_handle text, p_challenge_id uuid, p_delivery_id uuid)"
    ),
    (
        "request_auth.redeem_native_sign_in_code(p_identity_authority_id uuid, "
        "p_login_handle text, p_code_digest bytea, p_session_id uuid, p_token_digest bytea, "
        "p_token_fingerprint text, p_session_expires_at timestamp with time zone)"
    ),
    (
        "request_auth.register_session_webauthn_credential(p_session_id uuid, "
        "p_cooldown_seconds integer, p_challenge_digest bytea, p_credential_row_id uuid, "
        "p_credential_id_bytes bytea, p_public_key bytea, p_sign_count bigint, p_aaguid text, "
        "p_backup_eligible boolean, p_backup_state boolean, p_user_verified boolean, "
        "p_rp_id text, p_friendly_name text)"
    ),
    # 0049 (ADR 0026): session-less passkey ceremonies bound to one invitation or
    # recovery proof (digests only), their three atomic completions, the neutral
    # recovery request by verified email and the own sign-in-methods read.
    (
        "request_auth.begin_native_passkey_enrollment(p_id uuid, p_purpose text, "
        "p_binding_digest bytea, p_reference_id uuid, p_native_identity_id uuid, "
        "p_login_handle text, p_user_handle bytea, p_handle_digest bytea, "
        "p_challenge_digest bytea, p_expires_at timestamp with time zone)"
    ),
    "request_auth.read_native_passkey_enrollment(p_id uuid, p_handle_digest bytea)",
    "request_auth.read_native_recovery_intent_identity(p_recovery_id uuid, p_token_digest bytea)",
    "request_auth.read_native_sign_in_methods(p_native_identity_id uuid)",
    (
        "request_auth.enroll_account_invitation_with_passkey(p_identity_authority_id uuid, "
        "p_token_digest bytea, p_native_identity_id uuid, p_entitlement_id uuid, "
        "p_login_handle text, " + _PASSKEY_ENROLLMENT_TAIL
    ),
    (
        "request_auth.enroll_staff_invitee_with_passkey(p_identity_authority_id uuid, "
        "p_staff_invitation_id uuid, p_token_digest bytea, p_native_identity_id uuid, "
        "p_login_handle text, " + _PASSKEY_ENROLLMENT_TAIL
    ),
    (
        "request_auth.recover_native_identity_with_passkey(p_recovery_id uuid, "
        "p_token_digest bytea, " + _PASSKEY_ENROLLMENT_TAIL
    ),
    (
        "request_auth.queue_native_verified_recovery_by_address("
        "p_identity_authority_id uuid, p_normalized_address text, p_request_id uuid)"
    ),
    # 0006 (ADR 0021): single-use invitation-code enrollment, own-entitlement read and
    # session-revalidated self-service organization creation under the entitlement lock.
    (
        "request_auth.enroll_account_invitation(p_identity_authority_id uuid, "
        "p_token_digest bytea, p_native_identity_id uuid, p_credential_id uuid, "
        "p_entitlement_id uuid, p_login_handle text, p_password_verifier text)"
    ),
    (
        "request_auth.read_account_entitlement(p_identity_authority_id uuid, "
        "p_native_identity_id uuid)"
    ),
    (
        "request_auth.create_self_service_organization(p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_session_id uuid, p_idempotency_key_digest text, "
        "p_intent_digest text, p_organization_id uuid, p_organization_party_id uuid, "
        "p_controller_principal_id uuid, p_organization_key text, p_display_name text, "
        "p_timezone text, p_locale text, p_currency text, p_policy_key text, "
        "p_correlation_id uuid)"
    ),
    # 0043: trusted-context proposer gate (active HUMAN staff or active AGENT holding
    # staff.propose_invitation); returns the actor id, performs no business write.
    "request_cmd.assert_staff_invitation_proposer()",
    # 0042: current-password proof bound to one trusted session; no identity selector.
    "request_auth.read_native_session_password_credential(p_session_id uuid)",
    "request_auth.read_native_recovery_session_password_credential(p_session_id uuid)",
    (
        "request_auth.complete_native_recovery_with_password(p_session_id uuid, "
        "p_credential_id uuid, p_expected_recovery_epoch bigint, p_expected_verifier text, "
        "p_cooldown_seconds integer)"
    ),
    # 0038: bounded transport-only shared authentication admission; no direct state-table ACL.
    "request_auth.admit_http_authentication(p_limit integer)",
    # 0025: current HUMAN manager, tenant-local target and delegable ceiling;
    # revision-checked credential replacement, with no direct credential table ACL.
    "request_cmd.lock_agent_credential_manager(p_target uuid)",
    (
        "request_cmd.rotate_agent_credential(p_target uuid, p_expected bigint, "
        "p_credential uuid, p_digest bytea, p_fingerprint text, "
        "p_expiry timestamp with time zone)"
    ),
    # Metadata only; never returns token digest, fingerprint or plaintext.
    "request_read.agent_credential_metadata(p_target uuid)",
    # 0012: closed staff capability gate, current actor locks, no business writes.
    "request_cmd.lock_staff_command_authority(p_capability text)",
    # 0028: current controller-upgrade authority before an idempotency replay.
    "request_cmd.lock_controller_policy_upgrade_authority()",
    # 0027: original-root consent, cancellation, and own-request receipt reads.
    (
        "request_cmd.request_controller_policy_adoption(p_binding_id uuid, "
        "p_expected_authority_revision bigint, p_reason text, p_key_digest text, "
        "p_intent_digest text, p_correlation_id uuid)"
    ),
    (
        "request_cmd.withdraw_controller_policy_adoption(p_request_id uuid, "
        "p_expected_revision bigint, p_binding_id uuid, p_key_digest text, "
        "p_intent_digest text)"
    ),
    "request_cmd.read_controller_policy_adoption(p_request_id uuid, p_binding_id uuid)",
    # 0011: fixed-capability tenant-local profile locks/CAS; no authority writes.
    "request_cmd.lock_staff_member_profile(p_membership uuid)",
    (
        "request_cmd.write_staff_member_profile(p_membership uuid, p_expected bigint, "
        "p_name text, p_provenance text)"
    ),
    # 0005: exact business-Party Representation delegation to staff (manager-gated).
    (
        "request_engine.replace_staff_representations(p_membership_id uuid, "
        "p_authority_party_id uuid, p_expected_authority_revision bigint, "
        "p_desired_scopes text[], p_provenance_reference text)"
    ),
    # 0014: HUMAN agent-manager gate before replay, and exact business-Party
    # Representation delegation to a same-tenant AGENT (never delegable).
    "request_cmd.lock_agent_representation_manager(p_agent_principal_id uuid)",
    (
        "request_engine.replace_agent_representations(p_agent_principal_id uuid, "
        "p_authority_party_id uuid, p_expected_authority_revision bigint, "
        "p_desired_scopes text[], p_provenance_reference text)"
    ),
    # 0009: current manager gate and subject-proof-bound staff materialization.
    "request_cmd.assert_staff_invitation_manager()",
    "request_cmd.lock_staff_invitation_admin(p_id uuid)",
    (
        "request_cmd.lock_staff_invitation_acceptance(p_id uuid, p_digest text, "
        "p_authority uuid, p_identity uuid, p_session uuid)"
    ),
    (
        "request_cmd.materialize_invited_staff(p_id uuid, p_digest text, p_authority uuid, "
        "p_identity uuid, p_session uuid, p_membership uuid, p_principal uuid, p_binding uuid)"
    ),
    # 0007: current-tenant planner projection, not the private cross-tenant predicate.
    "request_read.staff_controller_is_effective(p_principal_id uuid)",
    # 0030: current HUMAN manager revalidation, bounded credential replacement,
    # and tenant-local inspection. Private state mutators remain owner-only.
    "request_cmd.assert_integration_manager(p_capability text)",
    (
        "request_cmd.rotate_integration_credential(p_principal_id uuid, "
        "p_expected_revision bigint, p_credential_id uuid, p_digest bytea, "
        "p_fingerprint text, p_expires_at timestamp with time zone, p_reference text)"
    ),
    "request_read.integrations(p_principal_id uuid, p_after uuid, p_limit integer)",
    (
        "request_cmd.acquire_idempotency(p_organization_id uuid, p_principal_id uuid, "
        "p_capability text, p_idempotency_key text, p_request_fingerprint text)"
    ),
    "request_cmd.cancel_scheduled_action(p_organization_id uuid, p_action_id uuid)",
    "request_cmd.complete_idempotency(p_idempotency_id uuid, p_result_data jsonb)",
    (
        "request_cmd.lock_outbox_message_claim(p_organization_id uuid, "
        "p_message_id uuid, p_claim_token uuid)"
    ),
    "request_cmd.lock_recovery_source_revision(p_organization_id uuid, p_service_queue_id uuid)",
    "request_cmd.lock_scheduled_action_claim(p_action_id uuid, p_claim_token uuid)",
    "request_cmd.lock_shared_capacity_roots(p_organization_id uuid, p_resource_ids uuid[])",
    (
        "request_cmd.mark_queue_entry_service_completed(p_organization_id uuid, "
        "p_queue_entry_id uuid, p_completed_at timestamp with time zone)"
    ),
    (
        "request_cmd.mark_queue_entry_service_started(p_organization_id uuid, "
        "p_queue_entry_id uuid, p_started_at timestamp with time zone)"
    ),
    # 0026: Booking's attendance primitive for a physical queue admission (B1).
    "request_cmd.record_reservation_queue_arrival(p_organization_id uuid, p_reservation_id uuid)",
    (
        "request_cmd.schedule_recovery_reassessment(p_organization_id uuid, "
        "p_service_queue_id uuid, p_revision bigint)"
    ),
    (
        "request_engine.bind_consumed_identity_candidate_v1(p_candidate_id uuid, "
        "p_party_id uuid, p_consent_fields text[], p_principal_id uuid)"
    ),
    (
        "request_engine.create_delegation(p_id uuid, p_delegator_principal_id uuid, "
        "p_delegate_principal_id uuid, p_purpose text, p_allowed_capabilities text[], "
        "p_not_before timestamp with time zone, p_expires_at timestamp with time zone, "
        "p_provenance_reference text)"
    ),
    (
        "request_engine.create_identity_exchange_candidate_v1(p_kind text, p_authority text, "
        "p_fingerprint text, p_principal_id uuid)"
    ),
    (
        "request_engine.create_identity_link_intent(p_intent_id uuid, "
        "p_actor_binding_id uuid, p_target_authority_id uuid, p_nonce_digest text, "
        "p_ttl_seconds integer, p_provenance_reference text)"
    ),
    "request_engine.current_authenticated_principal_id()",
    "request_engine.current_correlation_id()",
    "request_engine.current_organization_id()",
    # 0026: a queue's service-day timezone (location, else organization default, else UTC).
    "request_engine.service_queue_timezone(p_organization_id uuid, p_queue_id uuid)",
    (
        "request_engine.confirm_identity_link_intent(p_intent_id uuid, "
        "p_expected_actor_binding_revision bigint, p_native_identity_id uuid, "
        "p_binding_id uuid, p_provenance_reference text)"
    ),
    (
        "request_engine.confirm_identity_link_subject(p_intent_id uuid, "
        "p_expected_actor_binding_revision bigint, p_subject_id text, "
        "p_binding_id uuid, p_provenance_reference text)"
    ),
    (
        "request_engine.consume_identity_exchange_candidate_v1(p_candidate_id uuid, "
        "p_kind text, p_authority text, p_fingerprint text, p_principal_id uuid)"
    ),
    (
        "request_engine.identity_exchange_existing_party_v1(p_candidate_id uuid, "
        "p_principal_id uuid)"
    ),
    (
        "request_engine.invite_native_staff(p_membership_id uuid, p_principal_id uuid, "
        "p_binding_id uuid, p_identity_authority_id uuid, p_native_identity_id uuid, "
        "p_authority_anchor_party_id uuid, p_provenance_reference text)"
    ),
    (
        "request_engine.lock_current_party_authority(p_organization_id uuid, "
        "p_principal_id uuid, p_represented_party_id uuid, p_scope_key text)"
    ),
    (
        "request_engine.attest_inbound_contact_possession(p_organization_id uuid, "
        "p_channel text, p_normalized_value text, p_principal_id uuid)"
    ),
    (
        "request_engine.contact_possession_is_current(p_method text, "
        "p_last_attested_at timestamp with time zone)"
    ),
    (
        "request_engine.lock_inbound_contact_party_authority(p_organization_id uuid, "
        "p_channel text, p_normalized_value text, p_subject_party_id uuid, p_scope_key text)"
    ),
    # 0018: "the patient can confirm for themselves" (narrows booked-by); read-only, RLS.
    "request_engine.party_holds_own_contact(p_organization_id uuid, p_party_id uuid)",
    # 0020: a lapsed or staff-withdrawn number attests and books for nobody; read-only, RLS.
    (
        "request_engine.contact_value_untrusted(p_organization_id uuid, p_channel text, "
        "p_normalized_value text)"
    ),
    # 0021 (T2): the subject's own platform profile, narrow S0d-style definer bridge.
    "request_engine.subject_profile_status_v1(p_fingerprint text, p_principal_id uuid)",
    (
        "request_engine.save_subject_profile_v1(p_party_id uuid, p_fingerprint text, "
        "p_principal_id uuid)"
    ),
    "request_engine.claim_subject_profile_v1(p_fingerprint text, p_principal_id uuid)",
    (
        "request_engine.bind_subject_profile_v1(p_portable_party_id uuid, p_party_id uuid, "
        "p_principal_id uuid)"
    ),
    "request_engine.revoke_subject_profile_v1(p_fingerprint text, p_principal_id uuid)",
    "request_engine.lookup_active_service_classification(p_key text)",
    "request_engine.lookup_service_classification(p_id uuid)",
    (
        "request_engine.provision_agent(p_principal_id uuid, p_binding_id uuid, "
        "p_workload_identity_id uuid, p_credential_id uuid, p_identity_authority_id uuid, "
        "p_token_digest bytea, p_token_fingerprint text, p_credential_expires_at "
        "timestamp with time zone, p_display_name text, p_purpose text, "
        "p_sponsor_principal_id uuid, p_operating_mode text, p_provenance_reference text)"
    ),
    (
        "request_engine.publish_portable_party_v1(p_party_id uuid, p_kind text, "
        "p_authority text, p_fingerprint text, p_consent_fields text[], p_principal_id uuid)"
    ),
    "request_engine.read_discovery_booking_handoff(p_token_hash text)",
    "request_engine.read_identity_link_intent(p_intent_id uuid)",
    "request_engine.read_onboarding_identity_facts(p_organization_id uuid)",
    (
        "request_engine.provision_integration(p_principal_id uuid, p_binding_id uuid, "
        "p_workload_identity_id uuid, p_credential_id uuid, p_identity_authority_id uuid, "
        "p_token_digest bytea, p_token_fingerprint text, p_credential_expires_at "
        "timestamp with time zone, p_provenance_reference text)"
    ),
    (
        "request_engine.replace_agent_authority(p_principal_id uuid, "
        "p_expected_authority_revision bigint, p_desired_capabilities text[], "
        "p_provenance_reference text)"
    ),
    (
        "request_engine.replace_integration_authority(p_principal_id uuid, "
        "p_expected_authority_revision bigint, p_desired_capabilities text[], "
        "p_provenance_reference text)"
    ),
    (
        "request_engine.replace_staff_authority(p_membership_id uuid, "
        "p_expected_authority_revision bigint, p_desired_capabilities text[], "
        "p_provenance_reference text)"
    ),
    (
        "request_engine.resolve_current_party_authority(p_organization_id uuid, "
        "p_principal_id uuid, p_represented_party_id uuid, p_scope_key text)"
    ),
    (
        "request_engine.revoke_delegation(p_id uuid, p_expected_revision bigint, "
        "p_provenance_reference text)"
    ),
    (
        "request_engine.set_integration_status(p_principal_id uuid, "
        "p_expected_revision bigint, p_target_status text, p_provenance_reference text)"
    ),
    (
        "request_engine.transition_agent_profile(p_principal_id uuid, "
        "p_expected_revision bigint, p_target_status text, p_provenance_reference text)"
    ),
    (
        "request_engine.transition_identity_binding(p_binding_id uuid, "
        "p_expected_revision bigint, p_target_status text, p_provenance_reference text)"
    ),
    (
        "request_engine.transition_staff_membership(p_membership_id uuid, "
        "p_expected_revision bigint, p_target_status text, p_provenance_reference text)"
    ),
    (
        "request_engine.upgrade_controller_policy(p_target_principal_id uuid, "
        "p_source_policy_key text, p_target_policy_key text, "
        "p_expected_authority_revision bigint, p_provenance_reference text)"
    ),
    (
        "request_engine.upsert_agent_policy(p_agent_principal_id uuid, "
        "p_allowed_capabilities text[], p_denied_capabilities text[], "
        "p_risk_ceiling text, p_max_mutations_per_minute integer, "
        "p_provenance_reference text)"
    ),
    ("request_read.recovery_source_revision(p_organization_id uuid, p_service_queue_id uuid)"),
    # Auth callables from accepted migration history, now explicitly inventoried.
    # 0049: the completion carries the deployment's recovery cool-down.
    "request_auth.complete_native_recovery(p_native_identity_id uuid, p_cooldown_seconds integer)",
    (
        "request_auth.consume_native_recovery_intent(p_recovery_id uuid, p_token_digest "
        "bytea, p_new_credential_id uuid, p_new_verifier text)"
    ),
    "request_auth.consume_recovery_code(p_code_digest bytea)",
    (
        "request_auth.consume_recovery_code_and_rotate_password(p_code_digest bytea, "
        "p_new_credential_id uuid, p_new_verifier text)"
    ),
    (
        "request_auth.create_native_identity(p_identity_authority_id uuid, "
        "p_native_identity_id uuid, p_login_handle text, p_credential_id uuid, p_verifier "
        "text)"
    ),
    (
        "request_auth.create_native_recovery_intent(p_native_identity_id uuid, p_recovery_id "
        "uuid, p_token_digest bytea, p_token_fingerprint text, p_expires_at timestamp with "
        "time zone)"
    ),
    (
        "request_auth.create_native_session(p_native_identity_id uuid, p_credential_id uuid, "
        "p_session_id uuid, p_token_digest bytea, p_token_fingerprint text, p_expires_at "
        "timestamp with time zone)"
    ),
    (
        "request_auth.create_recovery_code_set(p_set_id uuid, p_native_identity_id uuid, "
        "p_setup_session_id uuid, p_code_digests bytea[])"
    ),
    (
        "request_auth.create_webauthn_challenge_with_user_handle(p_challenge_id uuid, "
        "p_purpose text, p_native_identity_id uuid, p_session_id uuid, p_setup_session_id "
        "uuid, p_challenge_digest bytea, p_expires_at timestamp with time zone, p_user_handle "
        "bytea)"
    ),
    "request_auth.disable_native_identity(p_native_identity_id uuid, p_reason text)",
    (
        "request_auth.finalize_discoverable_webauthn_authentication(p_challenge_digest bytea, "
        "p_credential_row_id uuid, p_sign_count bigint, p_backup_eligible boolean, "
        "p_backup_state boolean, p_user_verified boolean, p_session_id uuid, p_token_digest "
        "bytea, p_token_fingerprint text, p_expires_at timestamp with time zone, "
        "p_expected_authority_id uuid, p_user_handle bytea)"
    ),
    (
        "request_auth.finalize_setup_webauthn_registration(p_challenge_digest bytea, "
        "p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea, "
        "p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state "
        "boolean, p_user_verified boolean, p_setup_session_id uuid)"
    ),
    (
        "request_auth.finalize_webauthn_authentication(p_challenge_digest bytea, "
        "p_credential_row_id uuid, p_native_identity_id uuid, p_sign_count bigint, "
        "p_backup_eligible boolean, p_backup_state boolean, p_user_verified boolean, "
        "p_session_id uuid, p_token_digest bytea, p_token_fingerprint text, p_expires_at "
        "timestamp with time zone)"
    ),
    (
        "request_auth.finalize_webauthn_registration(p_challenge_digest bytea, "
        "p_credential_row_id uuid, p_credential_id_bytes bytea, p_public_key bytea, "
        "p_sign_count bigint, p_aaguid text, p_backup_eligible boolean, p_backup_state "
        "boolean, p_user_verified boolean, p_rp_id text, p_friendly_name text)"
    ),
    (
        "request_auth.finalize_webauthn_step_up(p_challenge_digest bytea, p_credential_row_id "
        "uuid, p_session_id uuid, p_native_identity_id uuid, p_sign_count bigint, "
        "p_backup_eligible boolean, p_user_verified boolean)"
    ),
    "request_auth.is_native_authority_ready(p_authority_id uuid)",
    (
        "request_auth.prepare_native_recovery_address(p_address_id uuid, p_native_identity_id "
        "uuid, p_kind text, p_normalized_address text, p_verification_id uuid, p_token_digest "
        "bytea, p_token_fingerprint text, p_expires_at timestamp with time zone)"
    ),
    "request_auth.promote_recovery_code_set(p_set_id uuid, p_native_identity_id uuid)",
    (
        "request_auth.queue_native_verified_recovery(p_identity_authority_id uuid, "
        "p_login_handle text, p_request_id uuid)"
    ),
    "request_auth.read_active_webauthn_identity(p_identity_authority_id uuid, p_login_handle text)",
    "request_auth.read_native_credential_verifier(p_credential_id uuid)",
    (
        "request_auth.read_native_password_credential(p_identity_authority_id uuid, "
        "p_login_handle text)"
    ),
    "request_auth.read_native_recovery_addresses(p_native_identity_id uuid)",
    "request_auth.read_native_recovery_readiness(p_native_identity_id uuid)",
    "request_auth.read_native_session(p_session_id uuid)",
    "request_auth.read_oidc_authorities()",
    "request_auth.read_platform_identity_bindings(p_identity_authority_id uuid, p_subject_id text)",
    "request_auth.read_recovery_code_set_summary(p_native_identity_id uuid)",
    (
        "request_auth.read_self_organizations(p_identity_authority_id uuid, p_subject_id "
        "text, p_after uuid, p_limit integer)"
    ),
    "request_auth.read_webauthn_challenge(p_challenge_digest bytea, p_purpose text)",
    "request_auth.read_webauthn_credential(p_credential_id_bytes bytea)",
    "request_auth.read_webauthn_credential_for_assertion(p_credential_id_bytes bytea)",
    "request_auth.read_webauthn_credentials(p_native_identity_id uuid)",
    # 0045/0047 (ADR 0023/0024): action-bound passkey proofs. Granted by those reviewed
    # migrations; the inventory was not updated with them at the time (found in 0048).
    (
        "request_auth.create_webauthn_action_challenge(p_id uuid, p_session_id uuid, "
        "p_native_identity_id uuid, p_organization_id uuid, p_principal_id uuid, "
        "p_action_kind text, p_action_digest bytea, p_challenge_digest bytea, "
        "p_expires_at timestamp with time zone)"
    ),
    (
        "request_auth.create_webauthn_platform_action_challenge(p_id uuid, p_session_id uuid, "
        "p_native_identity_id uuid, p_principal_id uuid, p_action_kind text, "
        "p_action_digest bytea, p_challenge_digest bytea, "
        "p_expires_at timestamp with time zone)"
    ),
    (
        "request_auth.finalize_webauthn_action_proof(p_challenge_digest bytea, "
        "p_credential_row_id uuid, p_session_id uuid, p_native_identity_id uuid, "
        "p_sign_count bigint, p_backup_eligible boolean, p_user_verified boolean, "
        "p_proof_digest bytea, p_proof_expires_at timestamp with time zone)"
    ),
    "request_auth.read_webauthn_action_challenge(p_challenge_digest bytea)",
    (
        "request_cmd.consume_webauthn_action_proof(p_proof_id uuid, p_proof_digest bytea, "
        "p_action_kind text, p_action_digest bytea, p_command text)"
    ),
    # 0048 (ADR 0025): the bearer session is the only selector; rename/revoke re-check a
    # <= 5 min proof and revoke refuses the last passkey of a password-less identity.
    "request_auth.read_own_webauthn_credentials(p_session_id uuid)",
    (
        "request_auth.rename_own_webauthn_credential(p_session_id uuid, "
        "p_credential_row_id uuid, p_friendly_name text)"
    ),
    "request_auth.revoke_own_webauthn_credential(p_session_id uuid, p_credential_row_id uuid)",
    "request_auth.read_workload_credential(p_credential_id uuid)",
    (
        "request_auth.reauthenticate_native_session(p_session_id uuid, p_credential_id uuid, "
        "p_expected_verifier text)"
    ),
    (
        "request_auth.rehash_native_password_verifier(p_credential_id uuid, "
        "p_native_identity_id uuid, p_new_verifier text)"
    ),
    (
        "request_auth.revoke_native_recovery_address(p_native_identity_id uuid, "
        "p_recovery_address_id uuid)"
    ),
    (
        "request_auth.revoke_native_session(p_native_identity_id uuid, p_session_id uuid, "
        "p_reason text)"
    ),
    "request_auth.revoke_native_sessions(p_native_identity_id uuid, p_reason text)",
    "request_auth.revoke_recovery_code_set(p_set_id uuid, p_reason text)",
    (
        "request_auth.revoke_webauthn_credential(p_credential_id uuid, p_native_identity_id "
        "uuid, p_reason text)"
    ),
    (
        "request_auth.rotate_native_password(p_native_identity_id uuid, "
        "p_expected_credential_id uuid, p_new_credential_id uuid, p_new_verifier text, "
        "p_reason text)"
    ),
    "request_auth.staff_invitation_target(p_id uuid, p_digest text)",
    "request_auth.touch_native_session(p_session_id uuid, p_min_interval_seconds integer)",
    "request_auth.verify_native_recovery_address(p_verification_id uuid, p_token_digest bytea)",
}
