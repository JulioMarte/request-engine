# Reviewed current request_engine table-contract exception sets for the runtime login
# proofs. Values are (SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES,
# TRIGGER) privilege tuples; every entry tracks an accepted, reviewed migration.

PRIVATE_GLOBAL_TABLES = {
    # 0015: private immutable administrative enrollment receipt; no runtime CRUD.
    "native_identity_provision_receipts",
    # 0013: technical retained-version evidence, isolated recorder definer only.
    "temporary_proof_retention_receipts",
    # 0024: isolated cleanup lease/result primitives, no ordinary runtime CRUD.
    "temporary_proof_cleanup_work",
    "temporary_proof_cleanup_results",
    "initial_controller_policies",
    "global_identities",
    "identity_recovery_issuance_reservations",
    # Accepted 0001: private native authentication provenance, definer writes only.
    "native_identity_recovery_facts",
    "native_identity_recovery_state",
    "native_recovery_address_facts",
    "native_recovery_address_verifications",
    "native_recovery_addresses",
    "native_recovery_delivery_facts",
    "native_recovery_delivery_requests",
    "platform_authority_lifecycle_facts",
    "platform_identity_disable_facts",
    "platform_configuration_facts",
    "platform_configuration_revisions",
    "platform_installation_claim_facts",
    "platform_instance",
    # 0038: transport-admission state is accessible only through its narrow definer function.
    "http_auth_admission_state",
    "platform_owner_policies",
    # Accepted 0001: platform control definer only, never tenant app CRUD.
    "platform_owner_invitation_facts",
    "platform_owner_invitations",
    "platform_owner_provisioning_facts",
    "platform_recovery_code_facts",
    "platform_secret_bindings",
    "platform_secret_mutations",
    "recovery_code_sets",
    "recovery_codes",
    "setup_pending_identity",
    "setup_pending_webauthn_credential",
    "setup_sessions",
    "webauthn_challenges",
    "webauthn_credentials",
    # 0048 (ADR 0025): append-only passkey register/rename/revoke facts, definer writes only.
    "webauthn_credential_facts",
    # 0049 (ADR 0026): session-less passkey ceremonies (digests only), definer writes only.
    "native_passkey_enrollments",
    # 0050 (ADR 0027): WhatsApp sign-in code challenges (HMAC digest only) and platform
    # WhatsApp deliveries of native authentication; definer access only.
    "native_sign_in_code_challenges",
    "native_auth_whatsapp_deliveries",
    # 0051 (ADR 0028): append-only password_added facts, definer writes only.
    "native_credential_facts",
    # 0052 (ADR 0029): optional login email and its append-only facts; definer access only.
    "native_login_emails",
    "native_login_email_facts",
    # 0045/0047 (ADR 0023/0024): action-bound passkey proofs, definer writes only. The
    # table predates this entry; the contract was red on it before ADR 0026.
    "webauthn_action_proofs",
    "shared_capacity_authority_events",
    "shared_capacity_bindings",
    "shared_capacity_claim_links",
    "shared_capacity_identities",
    # 0006 (ADR 0021): platform/account-plane facts, control-definer functions only.
    "account_invitations",
    "account_invitation_facts",
    "account_entitlements",
    "account_organization_creations",
}

# F2 taxonomy/discovery tables follow reviewed narrower shapes: taxonomy is
# registered/adjusted by the app but read through definer lookups; the
# authority-event ledger and handoffs are fully definer-mediated.
EXPECTED_TABLE_EXCEPTIONS = {
    # 0011: only four reviewed column SELECTs; profile writes are definer-mediated.
    "staff_member_profiles": (False,) * 7,
    "discovery_booking_handoffs": (False,) * 7,
    "service_classification_authority_events": (False,) * 7,
    # 0027 adoption requests expose only an exact column SELECT list; immutable
    # application facts remain fully mediated by reviewed definer operations.
    "controller_policy_adoption_requests": (False,) * 7,
    "controller_policy_adoption_facts": (False,) * 7,
    "service_classifications": (False,) * 7,
    # F4 recomputes assignment availability, legitimately deleting stale rows.
    "resource_location_availability": (True, True, True, True, False, False, False),
    # 0004: capability replacement deletes configuration link rows (audited).
    "resource_capability_assignments": (True, True, True, True, False, False, False),
    # S0b2 (§9.3): the party identity revision ledger is append-only for the
    # app role; UPDATE/DELETE are denied by grants and by the 0025 guard.
    "party_identity_revisions": (True, True, False, False, False, False, False),
    # 0038: global notification purpose catalog, changed only by migrations.
    "notification_purposes": (True, False, False, False, False, False, False),
    # Immutable/versioned facts: accepted 0001 ACLs deny table UPDATE. Separate
    # column-grant proofs cover the few explicitly mutable lifecycle columns.
    **dict.fromkeys(
        (
            "attendance_responses",
            "audit_records",
            "communication_escalations",
            "offering_resource_requirements",
            "offering_version_booking_policies",
            "offering_version_booking_terms",
            "offering_versions",
            "operational_recovery_escalations",
            "operational_recovery_executions",
            "operational_recovery_proposals",
            "queue_entry_operator_selections",
            "queue_entry_recall_holds",
            "queue_entry_skips",
            "reminder_acknowledgements",
            "request_definition_versions",
            "reservation_commercial_commitment_context_terms",
            "reservation_commercial_commitments",
            # 0002: append-only staff appointment notes (SELECT/INSERT only).
            "reservation_notes",
            # 0021: a patient's consent is recorded once and never edited.
            "subject_identity_consents",
            # 0023: who moved an appointment to another patient, history by privilege.
            "reservation_subject_changes",
            # 0028: ranges told to clients, advisory and append-only.
            "queue_estimate_log",
            # 0031: desk order facts (placement, priority kind), append-only.
            "queue_entry_placements",
            "queue_entry_priorities",
            # 0033: a called turn returned to waiting, append-only.
            "queue_entry_returns",
        ),
        (True, True, False, False, False, False, False),
    ),
    # Authority writes are mediated by reviewed commands, never ordinary table CRUD
    # (0003, 0006, 0019, 0024, 0025, 0026).
    **dict.fromkeys(
        (
            "agent_policies",
            "agent_profiles",
            "delegations",
            "identity_bindings",
            "principal_authority_grants",
            "staff_memberships",
        ),
        (True, False, False, False, False, False, False),
    ),
    # Private identity/provider/provisioning state (0001, 0006-0019, 0023, 0030).
    # This is deliberately an exact inventory, not permission inferred from names.
    **dict.fromkeys(
        (
            "identity_authorities",
            "identity_exchange_candidates",
            "identity_link_facts",
            "identity_link_intents",
            "identity_recovery_cases",
            "identity_recovery_delivery_tickets",
            "integration_governance_facts",
            "native_credentials",
            "native_identities",
            "native_recovery_intents",
            "native_sessions",
            "organization_party_bindings",
            "organization_provisioning_facts",
            "organization_root_provisioning_facts",
            "platform_bootstrap_intents",
            "platform_identity_recovery_facts",
            "portable_party_identifiers",
            "portable_party_identities",
            "portable_party_profiles",
            # 0021: the patient's platform profile, definer functions only.
            "portable_party_subject_profiles",
            "recovery_source_revisions",
            "workload_credentials",
            "workload_identities",
        ),
        (False,) * 7,
    ),
}
