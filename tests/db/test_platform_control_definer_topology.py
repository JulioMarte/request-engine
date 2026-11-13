from typing import Any, LiteralString, cast

import pytest
from psycopg import Connection, sql
from psycopg.errors import InsufficientPrivilege

PgConnection = Connection[Any]
pytestmark = [pytest.mark.postgres, pytest.mark.invariant, pytest.mark.security]

_RUNTIME = "request_platform_control"
_DEFINER = "request_platform_control_definer"
_PROVISIONER_FUNCTION = "request_platform.provision_tenant_provisioner(uuid, text, text)"
_NATIVE_PROVISIONER_FUNCTION = (
    "request_platform.provision_native_tenant_provisioner(uuid, uuid, uuid, uuid, text)"
)
_NATIVE_IDENTITY_FUNCTION = (
    "request_platform.provision_native_identity(uuid,uuid,text,uuid,text,text,text)"
)
_ROOT_FUNCTION = (
    "request_platform.provision_native_organization_root(uuid, text, text, uuid, uuid, "
    "uuid, uuid, text)"
)
_AUTH_LOCK_FUNCTION = "request_auth.lock_credentialed_native_identity(uuid, uuid)"
_POLICY_FUNCTION = "request_platform.select_initial_controller_policy(text)"
_OLD_ORGANIZATION_FUNCTION = "request_platform.provision_organization(uuid, text, text, text)"
_LIFECYCLE_FUNCTION = (
    "request_platform.transition_native_platform_provisioner"
    "(uuid, text, bigint, text, text, text, text)"
)
_CONTINUITY_ASSERT_FUNCTION = "request_platform.assert_other_platform_controller(uuid)"
_CONTINUITY_PREDICATE_FUNCTION = "request_platform.principal_is_effective_platform_controller(uuid)"
_ADOPTION_APPLY_FUNCTION = (
    "request_platform.apply_controller_policy_adoption(uuid,bigint,text,text)"
)
_ADOPTION_REVIEW_FUNCTION = "request_platform.review_controller_policy_adoption(uuid)"
_NATIVE_RECEIPT_COLUMNS = {
    ("native_identity_provision_receipts", column, privilege)
    for privilege, columns in (
        (
            "SELECT",
            (
                "actor_principal_id",
                "idempotency_key_digest",
                "intent_digest",
                "native_identity_id",
                "login_handle",
            ),
        ),
        (
            "INSERT",
            (
                "actor_principal_id",
                "idempotency_key_digest",
                "intent_digest",
                "native_identity_id",
                "login_handle",
                "correlation_id",
            ),
        ),
    )
    for column in columns
}
_EXPECTED_COLUMNS = {
    ("initial_controller_policies", "policy_key", "SELECT"),
    ("identity_bindings", "id", "SELECT"),
    ("identity_bindings", "organization_id", "SELECT"),
    ("identity_bindings", "principal_id", "SELECT"),
    ("identity_bindings", "principal_plane", "SELECT"),
    ("identity_bindings", "identity_authority_id", "SELECT"),
    ("identity_bindings", "subject_id", "SELECT"),
    ("identity_bindings", "status", "SELECT"),
    ("identity_bindings", "revision", "SELECT"),
    ("identity_bindings", "status", "UPDATE"),
    ("identity_bindings", "revision", "UPDATE"),
    ("identity_bindings", "revoked_at", "UPDATE"),
    ("principal_authority_grants", "granted_by_principal_id", "SELECT"),
    ("principal_authority_grants", "provenance_kind", "SELECT"),
    ("principal_authority_grants", "provenance_reference", "SELECT"),
    ("identity_authorities", "id", "SELECT"),
    ("identity_authorities", "kind", "SELECT"),
    ("identity_authorities", "status", "SELECT"),
    ("native_identities", "id", "SELECT"),
    ("native_identities", "identity_authority_id", "SELECT"),
    ("native_identities", "status", "SELECT"),
    ("native_credentials", "native_identity_id", "SELECT"),
    ("native_credentials", "kind", "SELECT"),
    ("native_credentials", "status", "SELECT"),
    ("identity_bindings", "id", "INSERT"),
    ("identity_bindings", "organization_id", "INSERT"),
    ("identity_bindings", "principal_id", "INSERT"),
    ("identity_bindings", "principal_plane", "INSERT"),
    ("identity_bindings", "identity_authority_id", "INSERT"),
    ("identity_bindings", "subject_id", "INSERT"),
    ("identity_bindings", "status", "INSERT"),
    ("organization_provisioning_facts", "organization_id", "INSERT"),
    ("organization_provisioning_facts", "provisioned_by_principal_id", "INSERT"),
    ("organization_provisioning_facts", "provenance_reference", "INSERT"),
    ("organization_root_provisioning_facts", "organization_id", "SELECT"),
    ("organization_root_provisioning_facts", "organization_party_id", "SELECT"),
    ("organization_root_provisioning_facts", "controller_principal_id", "SELECT"),
    ("organization_root_provisioning_facts", "controller_binding_id", "SELECT"),
    ("organization_root_provisioning_facts", "provisioned_by_principal_id", "SELECT"),
    ("organization_root_provisioning_facts", "initial_controller_policy_key", "SELECT"),
    ("organization_root_provisioning_facts", "provenance_reference", "SELECT"),
    ("organization_root_provisioning_facts", "organization_id", "INSERT"),
    ("organization_root_provisioning_facts", "organization_party_id", "INSERT"),
    ("organization_root_provisioning_facts", "controller_principal_id", "INSERT"),
    ("organization_root_provisioning_facts", "controller_binding_id", "INSERT"),
    ("organization_root_provisioning_facts", "provisioned_by_principal_id", "INSERT"),
    ("organization_root_provisioning_facts", "provenance_reference", "INSERT"),
    ("organizations", "id", "INSERT"),
    ("organizations", "organization_key", "INSERT"),
    ("organizations", "display_name", "INSERT"),
    ("parties", "id", "INSERT"),
    ("parties", "organization_id", "INSERT"),
    ("parties", "party_kind", "INSERT"),
    ("parties", "display_name", "INSERT"),
    ("party_identity_revisions", "organization_id", "INSERT"),
    ("party_identity_revisions", "party_id", "INSERT"),
    ("party_identity_revisions", "revision", "INSERT"),
    ("party_identity_revisions", "change_kind", "INSERT"),
    ("party_identity_revisions", "display_name", "INSERT"),
    ("party_identity_revisions", "active", "INSERT"),
    ("party_identity_revisions", "state", "INSERT"),
    ("principals", "id", "SELECT"),
    ("principals", "organization_id", "SELECT"),
    ("principals", "principal_plane", "SELECT"),
    ("principals", "principal_kind", "SELECT"),
    ("principals", "external_subject", "SELECT"),
    ("principals", "active", "SELECT"),
    ("principals", "authority_revision", "SELECT"),
    ("principals", "id", "INSERT"),
    ("principals", "organization_id", "INSERT"),
    ("principals", "principal_plane", "INSERT"),
    ("principals", "principal_kind", "INSERT"),
    ("principals", "external_subject", "INSERT"),
    ("principals", "authority_revision", "UPDATE"),
    ("principal_authority_grants", "principal_id", "SELECT"),
    ("principal_authority_grants", "principal_plane", "SELECT"),
    ("principal_authority_grants", "authority_plane", "SELECT"),
    # 0027's adoption command scopes its grant lookup to the tenant organization.
    ("principal_authority_grants", "organization_id", "SELECT"),
    ("principal_authority_grants", "capability_key", "SELECT"),
    ("principal_authority_grants", "delegable", "SELECT"),
    ("principal_authority_grants", "status", "SELECT"),
    ("principal_authority_grants", "id", "SELECT"),
    ("principal_authority_grants", "revision", "SELECT"),
    ("principal_authority_grants", "status", "UPDATE"),
    ("principal_authority_grants", "revision", "UPDATE"),
    ("principal_authority_grants", "revoked_at", "UPDATE"),
    ("principal_authority_grants", "revoked_by_principal_id", "UPDATE"),
    # 0027 adoption compares against the canonical target policy and locks the
    # tenant's membership rows before changing controller authority.
    ("initial_controller_policies", "grants", "SELECT"),
    ("staff_memberships", "id", "SELECT"),
    ("staff_memberships", "organization_id", "SELECT"),
    ("staff_memberships", "principal_id", "SELECT"),
    ("staff_memberships", "status", "SELECT"),
    ("staff_memberships", "id", "UPDATE"),
    ("platform_authority_lifecycle_facts", "id", "SELECT"),
    ("platform_authority_lifecycle_facts", "principal_id", "SELECT"),
    ("platform_authority_lifecycle_facts", "action", "SELECT"),
    ("platform_authority_lifecycle_facts", "intent_digest", "SELECT"),
    ("platform_authority_lifecycle_facts", "revision_after", "SELECT"),
    ("platform_authority_lifecycle_facts", "actor_principal_id", "SELECT"),
    ("platform_authority_lifecycle_facts", "capability_key", "SELECT"),
    ("platform_authority_lifecycle_facts", "idempotency_key_digest", "SELECT"),
    ("platform_authority_lifecycle_facts", "id", "INSERT"),
    ("platform_authority_lifecycle_facts", "principal_id", "INSERT"),
    ("platform_authority_lifecycle_facts", "action", "INSERT"),
    ("platform_authority_lifecycle_facts", "actor_principal_id", "INSERT"),
    ("platform_authority_lifecycle_facts", "actor_authentication_method", "INSERT"),
    ("platform_authority_lifecycle_facts", "reason_code", "INSERT"),
    ("platform_authority_lifecycle_facts", "external_case_reference", "INSERT"),
    ("platform_authority_lifecycle_facts", "revision_before", "INSERT"),
    ("platform_authority_lifecycle_facts", "revision_after", "INSERT"),
    ("platform_authority_lifecycle_facts", "correlation_id", "INSERT"),
    ("platform_authority_lifecycle_facts", "capability_key", "INSERT"),
    ("platform_authority_lifecycle_facts", "idempotency_key_digest", "INSERT"),
    ("platform_authority_lifecycle_facts", "intent_digest", "INSERT"),
    ("principal_authority_grants", "organization_id", "INSERT"),
    ("principal_authority_grants", "principal_id", "INSERT"),
    ("principal_authority_grants", "principal_plane", "INSERT"),
    ("principal_authority_grants", "authority_plane", "INSERT"),
    ("principal_authority_grants", "capability_key", "INSERT"),
    ("principal_authority_grants", "delegable", "INSERT"),
    ("principal_authority_grants", "granted_by_principal_id", "INSERT"),
    ("principal_authority_grants", "provenance_kind", "INSERT"),
    ("principal_authority_grants", "provenance_reference", "INSERT"),
    ("representations", "organization_id", "INSERT"),
    ("representations", "principal_id", "INSERT"),
    ("representations", "represented_party_id", "INSERT"),
    ("representations", "authority_kind", "INSERT"),
    ("representations", "scope_key", "INSERT"),
    ("identity_recovery_cases", "delivery_destination_reference", "INSERT"),
    ("identity_recovery_cases", "evidence_reference", "INSERT"),
    ("identity_recovery_issuance_reservations", "case_id", "SELECT"),
    ("identity_recovery_issuance_reservations", "generation", "SELECT"),
    ("identity_recovery_issuance_reservations", "idempotency_key_digest", "SELECT"),
    ("identity_recovery_issuance_reservations", "case_id", "INSERT"),
    ("identity_recovery_issuance_reservations", "generation", "INSERT"),
    ("identity_recovery_issuance_reservations", "idempotency_key_digest", "INSERT"),
    ("identity_recovery_cases", "id", "INSERT"),
    ("identity_recovery_cases", "reason_code", "INSERT"),
    ("identity_recovery_cases", "requester_principal_id", "INSERT"),
    ("identity_recovery_cases", "status", "INSERT"),
    ("identity_recovery_cases", "target_native_identity_id", "INSERT"),
    ("identity_recovery_cases", "approval_expires_at", "SELECT"),
    ("identity_recovery_cases", "approved_at", "SELECT"),
    ("identity_recovery_cases", "approver_principal_id", "SELECT"),
    ("identity_recovery_cases", "consumed_at", "SELECT"),
    ("identity_recovery_cases", "created_at", "SELECT"),
    ("identity_recovery_cases", "delivery_destination_reference", "SELECT"),
    ("identity_recovery_cases", "delivery_status", "SELECT"),
    ("identity_recovery_cases", "evidence_reference", "SELECT"),
    ("identity_recovery_cases", "id", "SELECT"),
    ("identity_recovery_cases", "issuance_generation", "SELECT"),
    ("identity_recovery_cases", "issued_at", "SELECT"),
    ("identity_recovery_cases", "proof_expires_at", "SELECT"),
    ("identity_recovery_cases", "reason_code", "SELECT"),
    ("identity_recovery_cases", "recovery_intent_id", "SELECT"),
    ("identity_recovery_cases", "requester_principal_id", "SELECT"),
    ("identity_recovery_cases", "revision", "SELECT"),
    ("identity_recovery_cases", "revoke_reason_code", "SELECT"),
    ("identity_recovery_cases", "revoked_at", "SELECT"),
    ("identity_recovery_cases", "status", "SELECT"),
    ("identity_recovery_cases", "target_native_identity_id", "SELECT"),
    ("identity_recovery_cases", "updated_at", "SELECT"),
    ("identity_recovery_cases", "approval_expires_at", "UPDATE"),
    ("identity_recovery_cases", "approved_at", "UPDATE"),
    ("identity_recovery_cases", "approver_principal_id", "UPDATE"),
    ("identity_recovery_cases", "delivery_status", "UPDATE"),
    ("identity_recovery_cases", "issuance_generation", "UPDATE"),
    ("identity_recovery_cases", "issued_at", "UPDATE"),
    ("identity_recovery_cases", "proof_expires_at", "UPDATE"),
    ("identity_recovery_cases", "recovery_intent_id", "UPDATE"),
    ("identity_recovery_cases", "revision", "UPDATE"),
    ("identity_recovery_cases", "revoke_reason_code", "UPDATE"),
    ("identity_recovery_cases", "revoked_at", "UPDATE"),
    ("identity_recovery_cases", "status", "UPDATE"),
    ("identity_recovery_cases", "updated_at", "UPDATE"),
    ("identity_recovery_delivery_tickets", "case_id", "INSERT"),
    ("identity_recovery_delivery_tickets", "destination_reference", "INSERT"),
    ("identity_recovery_delivery_tickets", "expires_at", "INSERT"),
    ("identity_recovery_delivery_tickets", "generation", "INSERT"),
    ("identity_recovery_delivery_tickets", "id", "INSERT"),
    ("identity_recovery_delivery_tickets", "secret_digest", "INSERT"),
    ("identity_recovery_delivery_tickets", "secret_reference", "INSERT"),
    ("identity_recovery_delivery_tickets", "status", "INSERT"),
    ("identity_recovery_delivery_tickets", "attempt_count", "SELECT"),
    ("identity_recovery_delivery_tickets", "case_id", "SELECT"),
    ("identity_recovery_delivery_tickets", "claim_token", "SELECT"),
    ("identity_recovery_delivery_tickets", "created_at", "SELECT"),
    ("identity_recovery_delivery_tickets", "delivered_at", "SELECT"),
    ("identity_recovery_delivery_tickets", "destination_reference", "SELECT"),
    ("identity_recovery_delivery_tickets", "expires_at", "SELECT"),
    ("identity_recovery_delivery_tickets", "generation", "SELECT"),
    ("identity_recovery_delivery_tickets", "id", "SELECT"),
    ("identity_recovery_delivery_tickets", "last_error_class", "SELECT"),
    ("identity_recovery_delivery_tickets", "lease_until", "SELECT"),
    ("identity_recovery_delivery_tickets", "max_attempts", "SELECT"),
    ("identity_recovery_delivery_tickets", "next_attempt_at", "SELECT"),
    ("identity_recovery_delivery_tickets", "secret_digest", "SELECT"),
    ("identity_recovery_delivery_tickets", "secret_reference", "SELECT"),
    ("identity_recovery_delivery_tickets", "status", "SELECT"),
    ("identity_recovery_delivery_tickets", "updated_at", "SELECT"),
    ("identity_recovery_delivery_tickets", "attempt_count", "UPDATE"),
    ("identity_recovery_delivery_tickets", "claim_token", "UPDATE"),
    ("identity_recovery_delivery_tickets", "delivered_at", "UPDATE"),
    ("identity_recovery_delivery_tickets", "last_error_class", "UPDATE"),
    ("identity_recovery_delivery_tickets", "lease_until", "UPDATE"),
    ("identity_recovery_delivery_tickets", "next_attempt_at", "UPDATE"),
    ("identity_recovery_delivery_tickets", "status", "UPDATE"),
    ("identity_recovery_delivery_tickets", "updated_at", "UPDATE"),
    ("native_recovery_intents", "id", "SELECT"),
    ("native_recovery_intents", "status", "SELECT"),
    ("native_recovery_intents", "revoked_at", "UPDATE"),
    ("native_recovery_intents", "status", "UPDATE"),
    ("platform_identity_recovery_facts", "action", "INSERT"),
    ("platform_identity_recovery_facts", "actor_authentication_method", "INSERT"),
    ("platform_identity_recovery_facts", "actor_principal_id", "INSERT"),
    ("platform_identity_recovery_facts", "capability_key", "INSERT"),
    ("platform_identity_recovery_facts", "case_id", "INSERT"),
    ("platform_identity_recovery_facts", "correlation_id", "INSERT"),
    ("platform_identity_recovery_facts", "external_case_reference", "INSERT"),
    ("platform_identity_recovery_facts", "id", "INSERT"),
    ("platform_identity_recovery_facts", "idempotency_key_digest", "INSERT"),
    ("platform_identity_recovery_facts", "intent_digest", "INSERT"),
    ("platform_identity_recovery_facts", "reason_code", "INSERT"),
    ("platform_identity_recovery_facts", "revision_after", "INSERT"),
    ("platform_identity_recovery_facts", "revision_before", "INSERT"),
    ("platform_identity_recovery_facts", "action", "SELECT"),
    ("platform_identity_recovery_facts", "actor_principal_id", "SELECT"),
    ("platform_identity_recovery_facts", "capability_key", "SELECT"),
    ("platform_identity_recovery_facts", "case_id", "SELECT"),
    ("platform_identity_recovery_facts", "id", "SELECT"),
    ("platform_identity_recovery_facts", "idempotency_key_digest", "SELECT"),
    ("platform_identity_recovery_facts", "intent_digest", "SELECT"),
    ("platform_identity_recovery_facts", "revision_after", "SELECT"),
    ("native_identities", "revision", "SELECT"),
    ("native_identities", "session_epoch", "SELECT"),
    ("native_identities", "disabled_at", "SELECT"),
    ("native_identities", "updated_at", "SELECT"),
    ("native_identities", "status", "UPDATE"),
    ("native_identities", "session_epoch", "UPDATE"),
    ("native_identities", "revision", "UPDATE"),
    ("native_identities", "updated_at", "UPDATE"),
    ("native_identities", "disabled_at", "UPDATE"),
    ("native_credentials", "revision", "SELECT"),
    ("native_credentials", "status", "UPDATE"),
    ("native_credentials", "revision", "UPDATE"),
    ("native_credentials", "revoked_at", "UPDATE"),
    ("native_recovery_intents", "native_identity_id", "SELECT"),
    ("native_sessions", "native_identity_id", "SELECT"),
    ("native_sessions", "status", "SELECT"),
    ("native_sessions", "status", "UPDATE"),
    ("native_sessions", "revoked_at", "UPDATE"),
    ("native_sessions", "revocation_reason", "UPDATE"),
    ("platform_identity_disable_facts", "actor_principal_id", "INSERT"),
    ("platform_identity_disable_facts", "affected_platform", "INSERT"),
    ("platform_identity_disable_facts", "affected_tenant_count", "INSERT"),
    ("platform_identity_disable_facts", "capability_key", "INSERT"),
    ("platform_identity_disable_facts", "correlation_id", "INSERT"),
    ("platform_identity_disable_facts", "external_case_reference", "INSERT"),
    ("platform_identity_disable_facts", "idempotency_key_digest", "INSERT"),
    ("platform_identity_disable_facts", "intent_digest", "INSERT"),
    ("platform_identity_disable_facts", "native_authority_id", "INSERT"),
    ("platform_identity_disable_facts", "native_identity_id", "INSERT"),
    ("platform_identity_disable_facts", "reason_code", "INSERT"),
    ("platform_identity_disable_facts", "revision_after", "INSERT"),
    ("platform_identity_disable_facts", "revision_before", "INSERT"),
    ("platform_identity_disable_facts", "actor_principal_id", "SELECT"),
    ("platform_identity_disable_facts", "affected_platform", "SELECT"),
    ("platform_identity_disable_facts", "affected_tenant_count", "SELECT"),
    ("platform_identity_disable_facts", "capability_key", "SELECT"),
    ("platform_identity_disable_facts", "id", "SELECT"),
    ("platform_identity_disable_facts", "idempotency_key_digest", "SELECT"),
    ("platform_identity_disable_facts", "intent_digest", "SELECT"),
    ("platform_identity_disable_facts", "native_identity_id", "SELECT"),
    ("platform_identity_disable_facts", "revision_after", "SELECT"),
    ("platform_instance", "singleton_key", "SELECT"),
    ("platform_instance", "id", "SELECT"),
    ("platform_instance", "state", "SELECT"),
    ("platform_instance", "revision", "SELECT"),
    ("platform_instance", "built_in_native_authority_id", "SELECT"),
    ("platform_instance", "built_in_workload_authority_id", "SELECT"),
    ("platform_instance", "created_at", "SELECT"),
    ("platform_instance", "claimed_at", "SELECT"),
    ("platform_instance", "initial_owner_principal_id", "SELECT"),
    ("platform_instance", "claim_provenance", "SELECT"),
    ("setup_sessions", "id", "SELECT"),
    ("setup_sessions", "instance_id", "SELECT"),
    ("setup_sessions", "token_digest", "SELECT"),
    ("setup_sessions", "token_fingerprint", "SELECT"),
    ("setup_sessions", "status", "SELECT"),
    ("setup_sessions", "mode", "SELECT"),
    ("setup_sessions", "revision", "SELECT"),
    ("setup_sessions", "created_at", "SELECT"),
    ("setup_sessions", "expires_at", "SELECT"),
    ("setup_sessions", "consumed_at", "SELECT"),
    ("setup_sessions", "revoked_at", "SELECT"),
    ("setup_sessions", "id", "INSERT"),
    ("setup_sessions", "instance_id", "INSERT"),
    ("setup_sessions", "token_digest", "INSERT"),
    ("setup_sessions", "token_fingerprint", "INSERT"),
    ("setup_sessions", "mode", "INSERT"),
    ("setup_sessions", "expires_at", "INSERT"),
    # 0065 instance claim: pending setup material + atomic finalize.
    ("platform_instance", "state", "UPDATE"),
    ("platform_instance", "revision", "UPDATE"),
    ("platform_instance", "claimed_at", "UPDATE"),
    ("platform_instance", "initial_owner_principal_id", "UPDATE"),
    ("platform_instance", "claim_provenance", "UPDATE"),
    ("setup_sessions", "status", "UPDATE"),
    ("setup_sessions", "revision", "UPDATE"),
    ("setup_sessions", "consumed_at", "UPDATE"),
    ("native_identities", "id", "INSERT"),
    ("native_identities", "identity_authority_id", "INSERT"),
    ("native_identities", "login_handle", "INSERT"),
    ("native_credentials", "id", "INSERT"),
    ("native_credentials", "native_identity_id", "INSERT"),
    ("native_credentials", "verifier", "INSERT"),
    ("webauthn_credentials", "id", "INSERT"),
    ("webauthn_credentials", "native_identity_id", "INSERT"),
    ("webauthn_credentials", "credential_id", "INSERT"),
    ("webauthn_credentials", "public_key", "INSERT"),
    ("webauthn_credentials", "sign_count", "INSERT"),
    ("webauthn_credentials", "aaguid", "INSERT"),
    ("webauthn_credentials", "backup_eligible", "INSERT"),
    ("webauthn_credentials", "backup_state", "INSERT"),
    ("webauthn_credentials", "user_verified", "INSERT"),
    ("setup_pending_identity", "id", "SELECT"),
    ("setup_pending_identity", "setup_session_id", "SELECT"),
    ("setup_pending_identity", "login_handle", "SELECT"),
    ("setup_pending_identity", "verifier", "SELECT"),
    ("setup_pending_identity", "status", "SELECT"),
    ("setup_pending_identity", "created_at", "SELECT"),
    ("setup_pending_identity", "promoted_at", "SELECT"),
    ("setup_pending_identity", "id", "INSERT"),
    ("setup_pending_identity", "setup_session_id", "INSERT"),
    ("setup_pending_identity", "login_handle", "INSERT"),
    ("setup_pending_identity", "verifier", "INSERT"),
    ("setup_pending_identity", "login_handle", "UPDATE"),
    ("setup_pending_identity", "verifier", "UPDATE"),
    ("setup_pending_identity", "status", "UPDATE"),
    ("setup_pending_identity", "promoted_at", "UPDATE"),
    ("setup_pending_webauthn_credential", "id", "SELECT"),
    ("setup_pending_webauthn_credential", "setup_session_id", "SELECT"),
    ("setup_pending_webauthn_credential", "credential_id", "SELECT"),
    ("setup_pending_webauthn_credential", "public_key", "SELECT"),
    ("setup_pending_webauthn_credential", "sign_count", "SELECT"),
    ("setup_pending_webauthn_credential", "aaguid", "SELECT"),
    ("setup_pending_webauthn_credential", "backup_eligible", "SELECT"),
    ("setup_pending_webauthn_credential", "backup_state", "SELECT"),
    ("setup_pending_webauthn_credential", "user_verified", "SELECT"),
    ("setup_pending_webauthn_credential", "status", "SELECT"),
    ("setup_pending_webauthn_credential", "id", "INSERT"),
    ("setup_pending_webauthn_credential", "setup_session_id", "INSERT"),
    ("setup_pending_webauthn_credential", "credential_id", "INSERT"),
    ("setup_pending_webauthn_credential", "public_key", "INSERT"),
    ("setup_pending_webauthn_credential", "sign_count", "INSERT"),
    ("setup_pending_webauthn_credential", "aaguid", "INSERT"),
    ("setup_pending_webauthn_credential", "backup_eligible", "INSERT"),
    ("setup_pending_webauthn_credential", "backup_state", "INSERT"),
    ("setup_pending_webauthn_credential", "user_verified", "INSERT"),
    ("setup_pending_webauthn_credential", "status", "UPDATE"),
    ("setup_pending_webauthn_credential", "promoted_at", "UPDATE"),
    ("recovery_code_sets", "setup_session_id", "SELECT"),
    ("recovery_code_sets", "native_identity_id", "SELECT"),
    ("recovery_code_sets", "status", "SELECT"),
    ("recovery_code_sets", "setup_session_id", "UPDATE"),
    ("recovery_code_sets", "native_identity_id", "UPDATE"),
    ("platform_owner_policies", "policy_key", "SELECT"),
    ("platform_owner_policies", "revision", "SELECT"),
    ("platform_owner_policies", "grants", "SELECT"),
    ("platform_installation_claim_facts", "instance_id", "SELECT"),
    ("platform_installation_claim_facts", "id", "SELECT"),
    ("platform_installation_claim_facts", "setup_session_id", "SELECT"),
    ("platform_installation_claim_facts", "owner_principal_id", "SELECT"),
    ("platform_installation_claim_facts", "native_identity_id", "SELECT"),
    ("platform_installation_claim_facts", "policy_key", "SELECT"),
    ("platform_installation_claim_facts", "claim_provenance", "SELECT"),
    ("platform_installation_claim_facts", "idempotency_key_digest", "SELECT"),
    ("platform_installation_claim_facts", "intent_digest", "SELECT"),
    ("platform_installation_claim_facts", "correlation_id", "SELECT"),
    ("platform_installation_claim_facts", "created_at", "SELECT"),
    ("platform_installation_claim_facts", "instance_id", "INSERT"),
    ("platform_installation_claim_facts", "setup_session_id", "INSERT"),
    ("platform_installation_claim_facts", "owner_principal_id", "INSERT"),
    ("platform_installation_claim_facts", "native_identity_id", "INSERT"),
    ("platform_installation_claim_facts", "policy_key", "INSERT"),
    ("platform_installation_claim_facts", "claim_provenance", "INSERT"),
    ("platform_installation_claim_facts", "idempotency_key_digest", "INSERT"),
    ("platform_installation_claim_facts", "intent_digest", "INSERT"),
    ("platform_installation_claim_facts", "correlation_id", "INSERT"),
    # 0071 Platform Owner readiness/provisioning.
    ("webauthn_credentials", "native_identity_id", "SELECT"),
    ("webauthn_credentials", "status", "SELECT"),
    ("webauthn_credentials", "user_verified", "SELECT"),
    ("recovery_code_sets", "id", "SELECT"),
    ("recovery_code_sets", "native_identity_id", "SELECT"),
    ("recovery_code_sets", "status", "SELECT"),
    ("recovery_codes", "set_id", "SELECT"),
    ("recovery_codes", "used_at", "SELECT"),
    ("platform_owner_policies", "policy_key", "SELECT"),
    ("platform_owner_policies", "revision", "SELECT"),
    ("platform_owner_policies", "grants", "SELECT"),
    ("platform_owner_provisioning_facts", "id", "SELECT"),
    ("platform_owner_provisioning_facts", "principal_id", "SELECT"),
    ("platform_owner_provisioning_facts", "native_identity_id", "SELECT"),
    ("platform_owner_provisioning_facts", "actor_principal_id", "SELECT"),
    ("platform_owner_provisioning_facts", "policy_key", "SELECT"),
    ("platform_owner_provisioning_facts", "provenance_reference", "SELECT"),
    ("platform_owner_provisioning_facts", "idempotency_key_digest", "SELECT"),
    ("platform_owner_provisioning_facts", "intent_digest", "SELECT"),
    ("platform_owner_provisioning_facts", "correlation_id", "SELECT"),
    ("platform_owner_provisioning_facts", "principal_id", "INSERT"),
    ("platform_owner_provisioning_facts", "native_identity_id", "INSERT"),
    ("platform_owner_provisioning_facts", "actor_principal_id", "INSERT"),
    ("platform_owner_provisioning_facts", "policy_key", "INSERT"),
    ("platform_owner_provisioning_facts", "provenance_reference", "INSERT"),
    ("platform_owner_provisioning_facts", "idempotency_key_digest", "INSERT"),
    ("platform_owner_provisioning_facts", "intent_digest", "INSERT"),
    ("platform_owner_provisioning_facts", "correlation_id", "INSERT"),
    # 0072 one-time Platform Owner invitations.
    ("platform_owner_invitations", "id", "SELECT"),
    ("platform_owner_invitations", "token_digest", "SELECT"),
    ("platform_owner_invitations", "token_fingerprint", "SELECT"),
    ("platform_owner_invitations", "status", "SELECT"),
    ("platform_owner_invitations", "revision", "SELECT"),
    ("platform_owner_invitations", "invited_by_principal_id", "SELECT"),
    ("platform_owner_invitations", "native_identity_id", "SELECT"),
    ("platform_owner_invitations", "provenance_reference", "SELECT"),
    ("platform_owner_invitations", "idempotency_key_digest", "SELECT"),
    ("platform_owner_invitations", "intent_digest", "SELECT"),
    ("platform_owner_invitations", "expires_at", "SELECT"),
    # 0016: the authorized 0014 invitation metadata projection needs these
    # timestamps; no token or write permission is added by this read contract.
    ("platform_owner_invitations", "created_at", "SELECT"),
    ("platform_owner_invitations", "enrolled_at", "SELECT"),
    ("platform_owner_invitations", "consumed_at", "SELECT"),
    ("platform_owner_invitations", "revoked_at", "SELECT"),
    ("platform_owner_invitations", "id", "INSERT"),
    ("platform_owner_invitations", "token_digest", "INSERT"),
    ("platform_owner_invitations", "token_fingerprint", "INSERT"),
    ("platform_owner_invitations", "invited_by_principal_id", "INSERT"),
    ("platform_owner_invitations", "provenance_reference", "INSERT"),
    ("platform_owner_invitations", "idempotency_key_digest", "INSERT"),
    ("platform_owner_invitations", "intent_digest", "INSERT"),
    ("platform_owner_invitations", "expires_at", "INSERT"),
    ("platform_owner_invitations", "status", "UPDATE"),
    ("platform_owner_invitations", "revision", "UPDATE"),
    ("platform_owner_invitations", "native_identity_id", "UPDATE"),
    ("platform_owner_invitations", "enrolled_at", "UPDATE"),
    ("platform_owner_invitations", "consumed_at", "UPDATE"),
    ("platform_owner_invitations", "revoked_at", "UPDATE"),
    # 0074 revocation replay reads only the exact immutable fact columns it needs.
    ("platform_owner_invitation_facts", "actor_principal_id", "SELECT"),
    ("platform_owner_invitation_facts", "action", "SELECT"),
    ("platform_owner_invitation_facts", "idempotency_key_digest", "SELECT"),
    ("platform_owner_invitation_facts", "intent_digest", "SELECT"),
    ("platform_owner_invitation_facts", "revision_after", "SELECT"),
    ("platform_owner_invitation_facts", "invitation_id", "INSERT"),
    ("platform_owner_invitation_facts", "action", "INSERT"),
    ("platform_owner_invitation_facts", "actor_principal_id", "INSERT"),
    ("platform_owner_invitation_facts", "native_identity_id", "INSERT"),
    ("platform_owner_invitation_facts", "revision_before", "INSERT"),
    ("platform_owner_invitation_facts", "revision_after", "INSERT"),
    ("platform_owner_invitation_facts", "correlation_id", "INSERT"),
    ("platform_owner_invitation_facts", "reason_code", "INSERT"),
    ("platform_owner_invitation_facts", "idempotency_key_digest", "INSERT"),
    ("platform_owner_invitation_facts", "intent_digest", "INSERT"),
}

_P7_CONFIGURATION_COLUMNS = {
    ("platform_configuration_revisions", "id", "SELECT"),
    ("platform_configuration_revisions", "configuration_kind", "SELECT"),
    ("platform_configuration_revisions", "provider_kind", "SELECT"),
    ("platform_configuration_revisions", "revision", "SELECT"),
    ("platform_configuration_revisions", "configuration", "SELECT"),
    ("platform_configuration_revisions", "secret_binding_id", "SELECT"),
    ("platform_configuration_revisions", "state", "SELECT"),
    ("platform_configuration_revisions", "created_by_principal_id", "SELECT"),
    ("platform_configuration_revisions", "created_at", "SELECT"),
    ("platform_configuration_revisions", "validated_at", "SELECT"),
    ("platform_configuration_revisions", "activated_at", "SELECT"),
    ("platform_configuration_revisions", "disabled_at", "SELECT"),
    ("platform_configuration_revisions", "id", "INSERT"),
    ("platform_configuration_revisions", "configuration_kind", "INSERT"),
    ("platform_configuration_revisions", "provider_kind", "INSERT"),
    ("platform_configuration_revisions", "revision", "INSERT"),
    ("platform_configuration_revisions", "configuration", "INSERT"),
    ("platform_configuration_revisions", "secret_binding_id", "INSERT"),
    ("platform_configuration_revisions", "created_by_principal_id", "INSERT"),
    ("platform_configuration_revisions", "state", "UPDATE"),
    ("platform_configuration_revisions", "validated_at", "UPDATE"),
    ("platform_configuration_revisions", "activated_at", "UPDATE"),
    ("platform_configuration_revisions", "disabled_at", "UPDATE"),
    ("platform_secret_bindings", "id", "SELECT"),
    ("platform_secret_bindings", "purpose", "SELECT"),
    ("platform_secret_bindings", "backend", "SELECT"),
    ("platform_secret_bindings", "secret_id", "SELECT"),
    ("platform_secret_bindings", "backend_version", "SELECT"),
    ("platform_secret_bindings", "status", "SELECT"),
    ("platform_secret_bindings", "revision", "SELECT"),
    ("platform_secret_bindings", "created_at", "SELECT"),
    ("platform_secret_bindings", "rotated_at", "SELECT"),
    ("platform_secret_bindings", "revoked_at", "SELECT"),
    ("platform_secret_bindings", "id", "INSERT"),
    ("platform_secret_bindings", "purpose", "INSERT"),
    ("platform_secret_bindings", "backend", "INSERT"),
    ("platform_secret_bindings", "secret_id", "INSERT"),
    ("platform_secret_bindings", "backend_version", "INSERT"),
    ("platform_secret_bindings", "backend_version", "UPDATE"),
    ("platform_secret_bindings", "status", "UPDATE"),
    ("platform_secret_bindings", "revision", "UPDATE"),
    ("platform_secret_bindings", "rotated_at", "UPDATE"),
    ("platform_secret_bindings", "revoked_at", "UPDATE"),
    ("platform_configuration_facts", "id", "SELECT"),
    ("platform_configuration_facts", "event_kind", "SELECT"),
    ("platform_configuration_facts", "configuration_revision_id", "SELECT"),
    ("platform_configuration_facts", "configuration_kind", "SELECT"),
    ("platform_configuration_facts", "revision", "SELECT"),
    ("platform_configuration_facts", "secret_binding_id", "SELECT"),
    ("platform_configuration_facts", "actor_principal_id", "SELECT"),
    ("platform_configuration_facts", "actor_authentication_method", "SELECT"),
    ("platform_configuration_facts", "correlation_id", "SELECT"),
    ("platform_configuration_facts", "detail", "SELECT"),
    ("platform_configuration_facts", "capability_key", "SELECT"),
    ("platform_configuration_facts", "idempotency_key_digest", "SELECT"),
    ("platform_configuration_facts", "intent_digest", "SELECT"),
    ("platform_configuration_facts", "created_at", "SELECT"),
    ("platform_configuration_facts", "event_kind", "INSERT"),
    ("platform_configuration_facts", "configuration_revision_id", "INSERT"),
    ("platform_configuration_facts", "configuration_kind", "INSERT"),
    ("platform_configuration_facts", "revision", "INSERT"),
    ("platform_configuration_facts", "secret_binding_id", "INSERT"),
    ("platform_configuration_facts", "actor_principal_id", "INSERT"),
    ("platform_configuration_facts", "actor_authentication_method", "INSERT"),
    ("platform_configuration_facts", "correlation_id", "INSERT"),
    ("platform_configuration_facts", "detail", "INSERT"),
    ("platform_configuration_facts", "capability_key", "INSERT"),
    ("platform_configuration_facts", "idempotency_key_digest", "INSERT"),
    ("platform_configuration_facts", "intent_digest", "INSERT"),
    ("platform_secret_mutations", "id", "SELECT"),
    ("platform_secret_mutations", "operation_kind", "SELECT"),
    ("platform_secret_mutations", "capability_key", "SELECT"),
    ("platform_secret_mutations", "actor_principal_id", "SELECT"),
    ("platform_secret_mutations", "actor_authentication_method", "SELECT"),
    ("platform_secret_mutations", "correlation_id", "SELECT"),
    ("platform_secret_mutations", "binding_id", "SELECT"),
    ("platform_secret_mutations", "secret_id", "SELECT"),
    ("platform_secret_mutations", "purpose", "SELECT"),
    ("platform_secret_mutations", "backend", "SELECT"),
    ("platform_secret_mutations", "expected_binding_revision", "SELECT"),
    ("platform_secret_mutations", "expected_backend_version", "SELECT"),
    ("platform_secret_mutations", "applied_backend_version", "SELECT"),
    ("platform_secret_mutations", "state", "SELECT"),
    ("platform_secret_mutations", "idempotency_key_digest", "SELECT"),
    ("platform_secret_mutations", "intent_digest", "SELECT"),
    ("platform_secret_mutations", "result_binding_id", "SELECT"),
    ("platform_secret_mutations", "result_binding_revision", "SELECT"),
    ("platform_secret_mutations", "result_binding_status", "SELECT"),
    ("platform_secret_mutations", "created_at", "SELECT"),
    ("platform_secret_mutations", "backend_applied_at", "SELECT"),
    ("platform_secret_mutations", "committed_at", "SELECT"),
    ("platform_secret_mutations", "reconcile_required_at", "SELECT"),
    ("platform_secret_mutations", "operation_kind", "INSERT"),
    ("platform_secret_mutations", "capability_key", "INSERT"),
    ("platform_secret_mutations", "actor_principal_id", "INSERT"),
    ("platform_secret_mutations", "actor_authentication_method", "INSERT"),
    ("platform_secret_mutations", "correlation_id", "INSERT"),
    ("platform_secret_mutations", "binding_id", "INSERT"),
    ("platform_secret_mutations", "secret_id", "INSERT"),
    ("platform_secret_mutations", "purpose", "INSERT"),
    ("platform_secret_mutations", "backend", "INSERT"),
    ("platform_secret_mutations", "expected_binding_revision", "INSERT"),
    ("platform_secret_mutations", "expected_backend_version", "INSERT"),
    ("platform_secret_mutations", "idempotency_key_digest", "INSERT"),
    ("platform_secret_mutations", "intent_digest", "INSERT"),
    ("platform_secret_mutations", "state", "UPDATE"),
    ("platform_secret_mutations", "applied_backend_version", "UPDATE"),
    ("platform_secret_mutations", "backend_applied_at", "UPDATE"),
    ("platform_secret_mutations", "reconcile_required_at", "UPDATE"),
    ("platform_secret_mutations", "result_binding_id", "UPDATE"),
    ("platform_secret_mutations", "result_binding_revision", "UPDATE"),
    ("platform_secret_mutations", "result_binding_status", "UPDATE"),
    ("platform_secret_mutations", "committed_at", "UPDATE"),
}

# Adoption command ACLs are column-scoped. This inventory must fail if a future
# migration reintroduces whole-table authority to the SECURITY DEFINER owner.
# 0006 (ADR 0021) self-service owner accounts: column-scoped access to the four
# private account tables plus profile defaults and the policy-catalog revision.
_SELF_SERVICE_ACCOUNT_COLUMNS = {
    *{
        ("account_invitations", column, "SELECT")
        for column in (
            "id",
            "token_digest",
            "delivery_channel",
            "destination_email",
            "max_organizations",
            "status",
            "revision",
            "delivery_status",
            "invited_by_principal_id",
            "native_identity_id",
            "intent_digest",
            "idempotency_key_digest",
            "created_at",
            "expires_at",
            "accepted_at",
            "revoked_at",
            # 0047 (ADR 0024): readable and insertable, never updatable (immutable).
            "recipient_phone_e164",
        )
    },
    *{
        ("account_invitations", column, "INSERT")
        for column in (
            "id",
            "token_digest",
            "token_fingerprint",
            "delivery_channel",
            "destination_email",
            "max_organizations",
            "delivery_status",
            "invited_by_principal_id",
            "provenance_reference",
            "idempotency_key_digest",
            "intent_digest",
            "expires_at",
            "recipient_phone_e164",
        )
    },
    *{
        ("account_invitations", column, "UPDATE")
        for column in (
            "status",
            "revision",
            "delivery_status",
            "native_identity_id",
            "accepted_at",
            "revoked_at",
            "revoke_reason_code",
        )
    },
    *{
        ("account_invitation_facts", column, "SELECT")
        for column in (
            "invitation_id",
            "action",
            "actor_principal_id",
            "idempotency_key_digest",
            "intent_digest",
        )
    },
    *{
        ("account_invitation_facts", column, "INSERT")
        for column in (
            "invitation_id",
            "action",
            "actor_principal_id",
            "native_identity_id",
            "revision_before",
            "revision_after",
            "reason_code",
            "delivery_status",
            "idempotency_key_digest",
            "intent_digest",
            "correlation_id",
        )
    },
    *{
        ("account_entitlements", column, "SELECT")
        for column in (
            "id",
            "identity_authority_id",
            "native_identity_id",
            "max_organizations",
            "organizations_created",
            "status",
            "revision",
            "granted_by_principal_id",
            "source_invitation_id",
        )
    },
    *{
        ("account_entitlements", column, "INSERT")
        for column in (
            "id",
            "identity_authority_id",
            "native_identity_id",
            "entitlement_key",
            "max_organizations",
            "granted_by_principal_id",
            "source_invitation_id",
        )
    },
    *{
        ("account_entitlements", column, "UPDATE")
        for column in ("organizations_created", "revision", "updated_at")
    },
    *{
        ("account_organization_creations", column, "SELECT")
        for column in (
            "entitlement_id",
            "organization_id",
            "controller_principal_id",
            "idempotency_key_digest",
            "intent_digest",
        )
    },
    *{
        ("account_organization_creations", column, "INSERT")
        for column in (
            "entitlement_id",
            "native_identity_id",
            "organization_id",
            "controller_principal_id",
            "sequence",
            "idempotency_key_digest",
            "intent_digest",
            "correlation_id",
        )
    },
    *{
        ("organizations", column, "INSERT")
        for column in ("default_timezone", "default_locale", "default_currency")
    },
    ("initial_controller_policies", "revision", "SELECT"),
}

_CONTROLLER_POLICY_ADOPTION_COLUMNS = (
    {
        ("controller_policy_adoption_requests", column, "SELECT")
        for column in (
            "id",
            "organization_id",
            "controller_principal_id",
            "controller_binding_id",
            "source_policy_key",
            "target_policy_key",
            "expected_authority_revision",
            "reason",
            "status",
            "revision",
            "created_at",
            "expires_at",
            "controller_native_identity_id",
            "controller_recovery_epoch",
        )
    }
    | {
        ("controller_policy_adoption_requests", column, "UPDATE")
        for column in ("status", "revision", "closed_at")
    }
    | {
        ("controller_policy_adoption_facts", column, "SELECT")
        for column in (
            "id",
            "request_id",
            "organization_id",
            "controller_principal_id",
            "source_policy_key",
            "target_policy_key",
            "authority_revision_before",
            "authority_revision_after",
            "added_capabilities",
            "idempotency_key_digest",
            "intent_digest",
            "platform_approver_principal_id",
            "platform_authority_revision",
            "applied_at",
            "controller_native_identity_id",
            "controller_recovery_epoch",
        )
    }
    | {
        ("controller_policy_adoption_facts", column, "INSERT")
        for column in (
            "request_id",
            "organization_id",
            "controller_principal_id",
            "controller_binding_id",
            "platform_approver_principal_id",
            "source_policy_key",
            "target_policy_key",
            "authority_revision_before",
            "authority_revision_after",
            "added_capabilities",
            "idempotency_key_digest",
            "intent_digest",
            "platform_authority_revision",
            "correlation_id",
            "controller_native_identity_id",
            "controller_recovery_epoch",
        )
    }
)


def test_platform_control_roles_have_exact_elevation(admin_conn: PgConnection) -> None:
    rows = admin_conn.execute(
        """
        SELECT rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole
          FROM pg_roles WHERE rolname IN (%s, %s) ORDER BY rolname
        """,
        (_RUNTIME, _DEFINER),
    ).fetchall()
    assert rows == [
        (_RUNTIME, False, False, False, False, False),
        (_DEFINER, False, False, True, False, False),
    ]


def test_platform_control_roles_have_no_memberships(admin_conn: PgConnection) -> None:
    rows = admin_conn.execute(
        """
        SELECT parent.rolname, member.rolname
          FROM pg_auth_members membership
          JOIN pg_roles parent ON parent.oid = membership.roleid
          JOIN pg_roles member ON member.oid = membership.member
         WHERE parent.rolname IN (%s, %s) OR member.rolname IN (%s, %s)
        """,
        (_RUNTIME, _DEFINER, _RUNTIME, _DEFINER),
    ).fetchall()
    assert rows == []


def test_platform_control_definer_has_only_reviewed_columns(
    admin_conn: PgConnection,
) -> None:
    rows = admin_conn.execute(
        """
        SELECT table_name, column_name, privilege_type
          FROM information_schema.column_privileges
         WHERE grantee = %s AND table_schema = 'request_engine'
        """,
        (_DEFINER,),
    ).fetchall()
    actual = {
        (cast(str, table), cast(str, column), cast(str, privilege))
        for table, column, privilege in rows
    }
    assert actual == (
        _EXPECTED_COLUMNS
        | _P7_CONFIGURATION_COLUMNS
        | _NATIVE_RECEIPT_COLUMNS
        | _CONTROLLER_POLICY_ADOPTION_COLUMNS
        | _SELF_SERVICE_ACCOUNT_COLUMNS
    )
    assert admin_conn.execute(
        """
            SELECT table_name, privilege_type
              FROM information_schema.role_table_grants
             WHERE grantee = %s AND table_schema = 'request_engine'
             ORDER BY table_name, privilege_type
            """,
        (_DEFINER,),
    ).fetchall() == [
        ("identity_recovery_issuance_reservations", "DELETE"),
    ]


@pytest.mark.parametrize(
    "role,statement",
    [
        (_DEFINER, "SELECT created_at FROM request_engine.native_identity_provision_receipts"),
        (_DEFINER, "SELECT correlation_id FROM request_engine.native_identity_provision_receipts"),
        (
            _DEFINER,
            "INSERT INTO request_engine.native_identity_provision_receipts"
            "(created_at) VALUES(clock_timestamp())",
        ),
        (
            _DEFINER,
            "UPDATE request_engine.native_identity_provision_receipts "
            "SET login_handle='forbidden' WHERE false",
        ),
        (_DEFINER, "DELETE FROM request_engine.native_identity_provision_receipts WHERE false"),
        (
            _RUNTIME,
            "SELECT actor_principal_id FROM request_engine.native_identity_provision_receipts",
        ),
        (
            _RUNTIME,
            "INSERT INTO request_engine.native_identity_provision_receipts"
            "(actor_principal_id) VALUES(NULL)",
        ),
        (
            "request_engine_app",
            "SELECT actor_principal_id FROM request_engine.native_identity_provision_receipts",
        ),
        (
            "request_engine_app",
            "INSERT INTO request_engine.native_identity_provision_receipts"
            "(actor_principal_id) VALUES(NULL)",
        ),
    ],
)
def test_native_receipt_columns_deny_unnecessary_and_runtime_access(
    admin_conn: PgConnection, role: str, statement: str
) -> None:
    # Real role checks precede constraints, so invalid placeholder rows cannot
    # manufacture a passing denial through a NOT NULL or FK failure instead.
    with pytest.raises(InsufficientPrivilege), admin_conn.transaction():
        admin_conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        admin_conn.execute(cast(LiteralString, statement))


def test_platform_control_definer_uses_native_auth_only_through_lock_boundary(
    admin_conn: PgConnection,
) -> None:
    assert admin_conn.execute(
        "SELECT has_schema_privilege(%s, 'request_auth', 'USAGE')",
        (_DEFINER,),
    ).fetchone() == (True,)
    assert admin_conn.execute(
        "SELECT has_schema_privilege(%s, 'request_auth', 'CREATE')",
        (_DEFINER,),
    ).fetchone() == (False,)
    assert admin_conn.execute(
        "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
        (_DEFINER, _AUTH_LOCK_FUNCTION),
    ).fetchone() == (True,)
    for function in (_CONTINUITY_ASSERT_FUNCTION, _CONTINUITY_PREDICATE_FUNCTION):
        assert admin_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (_DEFINER, function),
        ).fetchone() == (True,)
    for role in (_RUNTIME, "request_engine_app", "public"):
        assert admin_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (role, _AUTH_LOCK_FUNCTION),
        ).fetchone() == (False,)
        for function in (_CONTINUITY_ASSERT_FUNCTION, _CONTINUITY_PREDICATE_FUNCTION):
            assert admin_conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, function),
            ).fetchone() == (False,)


def test_controller_policy_adoption_functions_have_narrow_control_authority(
    admin_conn: PgConnection,
) -> None:
    expected = {
        "apply_controller_policy_adoption": (
            "p_request_id uuid, p_expected_revision bigint, p_key_digest text, p_intent_digest text"
        ),
        "review_controller_policy_adoption": "p_request_id uuid",
    }
    rows = admin_conn.execute(
        """
        SELECT p.proname, pg_get_function_identity_arguments(p.oid),
               pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig
          FROM pg_proc p
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE p.oid = ANY(%s::regprocedure[])
         ORDER BY 1
        """,
        ([_ADOPTION_APPLY_FUNCTION, _ADOPTION_REVIEW_FUNCTION],),
    ).fetchall()
    assert {cast(str, name): cast(str, arguments) for name, arguments, *_ in rows} == expected
    assert all(
        cast(str, owner) == _DEFINER
        and bool(security_definer)
        and config == ["search_path=pg_catalog, request_engine, request_platform, pg_temp"]
        for _, _, owner, security_definer, config in rows
    )

    # The privileged code is callable only through the explicit platform-control
    # runtime identity. Ownership is exact; neither PUBLIC nor tenant app access
    # receives a second path into the definer routines.
    for function in (_ADOPTION_APPLY_FUNCTION, _ADOPTION_REVIEW_FUNCTION):
        assert admin_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (_RUNTIME, function),
        ).fetchone() == (True,)
        for role in ("request_engine_app", "public"):
            assert admin_conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                (role, function),
            ).fetchone() == (False,)


def test_only_platform_control_runtime_can_execute_commands(
    admin_conn: PgConnection,
) -> None:
    for function in (
        _PROVISIONER_FUNCTION,
        _NATIVE_PROVISIONER_FUNCTION,
        _NATIVE_IDENTITY_FUNCTION,
        _ROOT_FUNCTION,
        _POLICY_FUNCTION,
        _LIFECYCLE_FUNCTION,
    ):
        assert admin_conn.execute(
            "SELECT has_function_privilege(%s, %s, 'EXECUTE')",
            (_RUNTIME, function),
        ).fetchone() == (True,)
        assert admin_conn.execute(
            "SELECT has_function_privilege('request_engine_app', %s, 'EXECUTE')",
            (function,),
        ).fetchone() == (False,)
        assert admin_conn.execute(
            "SELECT has_function_privilege('public', %s, 'EXECUTE')",
            (function,),
        ).fetchone() == (False,)

    assert admin_conn.execute(
        "SELECT to_regprocedure(%s)",
        (_OLD_ORGANIZATION_FUNCTION,),
    ).fetchone() == (None,)
