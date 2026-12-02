#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT_DIR"

ARTIFACT_DIR="${CURRENT_PRODUCT_CI_ARTIFACT_DIR:-.ci/current-product}"
mkdir -p "$ARTIFACT_DIR"

python scripts/ci/normalize_ci_line_endings.py
uv sync --all-groups

# Current-product proof follows the repository's accepted migration head. Future
# schema changes append 0002+ revisions; the accepted 0001 is verified
# independently below and must never be rewritten merely to match a later head.
mapfile -t repository_heads < <(uv run alembic heads | awk 'NF {print $1}')
if [[ ${#repository_heads[@]} -ne 1 ]]; then
  printf 'expected exactly one Alembic head, found %s: %s\n' \
    "${#repository_heads[@]}" "${repository_heads[*]:-<none>}" >&2
  exit 1
fi
expected_head="${repository_heads[0]}"

uv run alembic upgrade head
actual_head="$(psql -Atc 'SELECT version_num FROM alembic_version')"
if [[ "$actual_head" != "$expected_head" ]]; then
  echo "unexpected Alembic head: repository=$expected_head database=$actual_head" >&2
  exit 1
fi

# Audit the effective PostgreSQL model at current HEAD. This catalog is current
# product evidence and may legitimately diverge from the immutable 0001 after a
# reviewed 0002+ migration is introduced.
uv run python scripts/db/export_schema_catalog.py \
  --output "$ARTIFACT_DIR/schema-catalog.json"
uv run python scripts/db/analyze_schema_cohesion.py \
  --catalog "$ARTIFACT_DIR/schema-catalog.json" \
  --output "$ARTIFACT_DIR/schema-cohesion-analysis.json"

# Separately prove that the accepted 0001 baseline remains installable and
# internally coherent in a clean PostgreSQL 18 cluster. This protects the root
# migration without imposing a permanent equality between 0001 and current HEAD.
bash scripts/db/prove_baseline_integrity.sh "$ARTIFACT_DIR"

# PostgreSQL roles are cluster-global while Alembic state is database-local.
# Prove that post-baseline control-plane roles do not poison a second Request
# Engine database in the same cluster: 0001 must still install and that database
# must then reach the exact current HEAD by safely reusing verified shared roles.
uv run python scripts/db/prove_multidatabase_migration_compatibility.py

# Current schema/runtime and operational-profile guarantees.
uv run pytest \
  tests/integration/f1_operational_profile/test_schema.py \
  tests/integration/f1_operational_profile/test_runtime_privileges.py \
  tests/db/test_runtime_immutable_table_privileges.py \
  tests/db/test_runtime_role_topology.py \
  tests/db/test_runtime_privilege_boundary.py \
  tests/db/test_schema_index_cohesion.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/schema.xml"

uv run pytest \
  tests/integration/f1_operational_profile/test_business_info.py \
  tests/integration/f1_operational_profile/test_catalog_contextual_discovery.py \
  tests/integration/f1_operational_profile/test_catalog_readiness.py \
  tests/integration/f1_operational_profile/test_foreign_tenant_opacity.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/business-info.xml"

uv run pytest \
  tests/integration/f1_operational_profile/test_operational_commands.py \
  tests/integration/f1_operational_profile/test_catalog_schedule_admission.py \
  tests/integration/f1_operational_profile/test_operational_profile_commands.py \
  tests/integration/f1_operational_profile/test_contextual_config_commands.py \
  tests/integration/f1_operational_profile/test_contextual_supply_lifecycle_commands.py \
  tests/integration/f1_operational_profile/test_resource_wide_schedule_exception_command.py \
  tests/integration/f1_operational_profile/test_semantic_surface_gaps.py \
  tests/integration/f1_operational_profile/test_public_contact_normalization.py \
  tests/integration/f1_operational_profile/test_contextual_terms_supersession.py \
  tests/integration/f1_operational_profile/test_contextual_configuration_races.py \
  tests/integration/f1_operational_profile/test_configuration_command_authority_matrix.py \
  tests/integration/f1_operational_profile/test_supply_configuration_reads.py \
  tests/integration/f1_operational_profile/test_catalog_administration_reads.py \
  tests/integration/f1_operational_profile/test_queue_configuration_reads.py \
  tests/db/test_catalog_booking_policy_override.py \
  tests/db/test_organization_channel_policies.py \
  tests/db/test_channel_policy_creation_race.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/semantic-commands.xml"

uv run pytest \
  tests/integration/f1_operational_profile/test_contextual_booking.py \
  tests/integration/f1_operational_profile/test_context_only_commercial_booking.py \
  tests/integration/f1_operational_profile/test_multi_resource_commercial_provenance.py \
  tests/integration/f1_operational_profile/test_contextual_booking_races.py \
  tests/integration/f1_operational_profile/test_contextual_booking_additional_races.py \
  tests/integration/f1_operational_profile/test_contextual_temporal_provenance.py \
  tests/integration/f1_operational_profile/test_contextual_shared_capacity.py \
  tests/integration/f1_operational_profile/test_contextual_dst_and_authority.py \
  tests/integration/f1_operational_profile/test_capability_flow.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/contextual-booking.xml"

# Principal trust-root, standing authority, identity bindings, platform-control,
# one-time bootstrap intents, atomic root establishment, bounded A->B provisioning,
# atomic B->tenant-root provisioning and tenant staff lifecycle are current
# product truth after baseline.
uv run pytest \
  tests/db/test_principal_trust_root.py \
  tests/db/test_principal_authority_grants.py \
  tests/db/test_identity_bindings.py \
  tests/db/test_identity_binding_reads.py \
  tests/db/test_identity_binding_lifecycle.py \
  tests/db/test_platform_control_read_boundary.py \
  tests/db/test_platform_organization_directory.py \
  tests/db/test_platform_definer_topology.py \
  tests/db/test_platform_root_bootstrap_intents.py \
  tests/db/test_platform_root_bootstrap_consume.py \
  tests/db/test_platform_root_bootstrap_definer_topology.py \
  tests/db/test_platform_tenant_provisioner.py \
  tests/db/test_native_platform_provisioning.py \
  tests/db/test_native_identity_admin_provision.py \
  tests/db/test_initial_controller_policy.py \
  tests/db/test_local_stack_revision_guard.py \
  tests/db/test_tenant_controller_v9_adoption.py \
  tests/db/test_native_tenant_root_bootstrap.py \
  tests/db/test_native_identity_actor_runtime.py \
  tests/db/test_native_human_auth_runtime.py \
  tests/db/test_native_recovery_lock_order.py \
  tests/db/test_native_authority_suspension.py \
  tests/db/test_native_authority_suspension_locks.py \
  tests/db/test_native_enrollment_outcomes.py \
  tests/db/test_native_authority_probe.py \
  tests/db/test_http_sql_execution_budget.py \
  tests/db/test_shared_http_auth_admission.py \
  tests/db/test_operator_metrics_projection.py \
  tests/db/test_change_feed_signal.py \
  tests/db/test_operator_alert_smoke_setup.py \
  tests/db/test_workload_authentication.py \
  tests/db/test_agent_governance.py \
  tests/db/test_agent_governance_reader.py \
  tests/db/test_agent_credential_rotation.py \
  tests/db/test_self_authority_reader.py \
  tests/db/test_self_organization_discovery.py \
  tests/db/test_self_service_business_accounts.py \
  tests/db/test_resource_authority_inspection.py \
  tests/db/test_agent_policy.py \
  tests/db/test_delegation_concurrency.py \
  tests/db/test_integration_governance.py \
  tests/db/test_v3_tenant_reference_integrity.py \
  tests/db/test_staff_membership_lifecycle.py \
  tests/db/test_staff_member_profiles.py \
  tests/db/test_staff_membership_history.py \
  tests/db/test_staff_replay_authority.py \
  tests/db/test_temporary_proof_inventory.py \
  tests/db/test_temporary_proof_cleanup_worker.py \
  tests/db/test_staff_email_invitations.py \
  tests/db/test_staff_invitation_delivery.py \
  tests/db/test_staff_invitation_proposals.py \
  tests/db/test_staff_invitation_links.py \
  tests/db/test_staff_invitation_roles.py \
  tests/db/test_staff_representation_delegation.py \
  tests/db/test_party_third_party_authority.py \
  tests/db/test_holder_secretary_authority.py \
  tests/db/test_identity_governance_audit.py \
  tests/db/test_controller_policy_upgrade.py \
  tests/db/test_controller_policy_adoption_provenance.py \
  tests/db/test_identity_onboarding_readiness.py \
  tests/db/test_staff_invitation_anchor_authority.py \
  tests/db/test_platform_control_definer_topology.py \
  tests/db/test_platform_provisioner_lifecycle.py \
  tests/db/test_native_identity_global_disable.py \
  tests/db/test_identity_topology_gate.py \
  tests/db/test_identity_topology_races.py \
  tests/db/test_identity_recovery_governance.py \
  tests/db/test_identity_link_self.py \
  tests/db/test_identity_link_hardening.py \
  tests/db/test_identity_link_subject.py \
  tests/db/test_native_multi_session.py \
  tests/db/test_platform_instance_setup.py \
  tests/db/test_instance_claim.py \
  tests/db/test_native_reauth_freshness.py \
  tests/db/test_native_password_proof_finalization.py \
  tests/db/test_password_rehash.py \
  tests/db/test_platform_configuration_foundation.py \
  tests/db/test_platform_configuration_governance.py \
  tests/db/test_recovery_code_persistence.py \
  tests/db/test_native_recovery_addresses.py \
  tests/db/test_webauthn_persistence.py \
  tests/db/test_webauthn_concurrency.py \
  tests/db/test_webauthn_challenge_retention.py \
  tests/db/test_webauthn_action_proofs.py \
  tests/db/test_platform_action_proofs.py   tests/db/test_webauthn_self_service.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/principal-authority.xml"

# F2 is part of current product truth, not a detached feature-local proof. Run the
# complete F2 PostgreSQL proof set so the exact-head gate covers candidate and
# handoff fences, privileges, public projection, publication concurrency, exact
# radius semantics and taxonomy lifecycle against the production migration head.
uv run pytest \
  tests/db/test_f2_*.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/f2-discovery-db.xml"

# F3 live-service operations are current product truth. Run the complete F3
# PostgreSQL proof set so lifecycle, temporal authority, tenant opacity and
# adversarial races execute against the same accepted migration head.
uv run pytest \
  tests/db/test_f3_*.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/f3-live-service-db.xml"

# F4 projections are advisory reads over current product truth. Keep their
# PostgreSQL authority, tenant-opacity, snapshot and no-lock proofs on the same
# accepted migration head so customer projection safety cannot regress silently.
uv run pytest \
  tests/db/test_f4_*.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/f4-live-capacity-db.xml"

# The deterministic F4 workload/deduplication rules are current contracts even
# though they do not require PostgreSQL themselves. Their JUnit evidence belongs
# in the same current guarantee packet as the DB-backed F4 proofs.
uv run pytest \
  tests/modules/live_capacity/test_planned_duration_fallback.py \
  tests/modules/live_capacity/test_deduplication.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/live-capacity-contract.xml"

# The reusable privileged-authentication guard is a pure policy contract. Run it
# in the current-product packet so its guarantee is backed by executed evidence.
uv run pytest \
  tests/unit/platform/security/test_privileged_authentication.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/privileged-authentication.xml"


# P7 platform configuration HTTP governance is current product truth. Keep the
# module-owned route/capability contract, secret-payload rejection and strong
# step-up proof in the same evidence packet as the database governance proofs.
uv run pytest \
  tests/modules/platform_configuration/test_http_contract.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/platform-configuration-http.xml"

# P7 secret administration and managed runtime are current product truth. Keep
# the secret-lifecycle reconciliation, hot-reload cache/invalidation, typed SMTP
# provider proofs and the real-server SMTP TLS/AUTH transport-security proof in
# the same evidence packet so the corresponding guarantees are backed by
# executed evidence rather than dormant unit files.
uv run pytest \
  tests/unit/platform/secrets/test_platform_secret_administration.py \
  tests/modules/platform_configuration/test_runtime_resolver.py \
  tests/modules/platform_configuration/test_runtime_invalidation.py \
  tests/modules/platform_configuration/test_smtp_provider.py \
  tests/modules/platform_configuration/test_smtp_tls_protocol.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/platform-configuration-runtime.xml"

# The resolver's polling backstop must converge on the PostgreSQL ACTIVE revision
# even when no LISTEN/NOTIFY invalidation reaches the process. Run the real
# Postgres poll-convergence proof on the accepted migration head.
uv run pytest \
  tests/db/test_platform_configuration_hot_reload.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/platform-configuration-hot-reload.xml"

# Tenant RLS catalog isolation is current-product truth. Run the adversarial
# catalog enumeration against the accepted Alembic head so post-baseline tenant
# tables cannot silently ship without FORCE RLS and a tenant-bound policy.
uv run pytest \
  tests/db/test_v3_tenant_isolation_adversarial.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/tenant-isolation-adversarial.xml"

# F5 operational recovery is current product truth. Keep its workflow/RLS/
# freshness and escalation-fact PostgreSQL proofs on the same accepted
# migration head so recovery guarantees cannot regress silently.
uv run pytest \
  tests/db/test_f5_*.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/f5-recovery-db.xml"

# The reviewed runtime function surface is fail-closed truth: the app role may
# execute only the functions an accepted migration granted. Run the real-login
# inventory on current HEAD so new grants cannot ship outside review.
uv run pytest \
  tests/db/test_v3_app_function_privilege_inventory.py \
  tests/db/test_v3_runtime_privilege_contract.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/app-function-inventory.xml"

# HTTP idempotency is a current externally-retryable command guarantee. These
# proofs carry the invariant evidence that the broader E2E idempotency coverage
# alone does not label explicitly.
uv run pytest \
  tests/integration/v3_first_vertical/test_http_idempotency_failure.py \
  tests/integration/v3_first_vertical/test_http_request_idempotency_failure.py \
  tests/integration/v3_first_vertical/test_request_definition_administration.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/idempotency.xml"

# Worker crash/retry, lease fencing, notification escalation and provider-outcome
# interpretation are current product guarantees. Their paths are historical V3
# names only; execution here is based on the invariants they prove.
uv run pytest \
  tests/integration/v3_worker_runtime/test_process_crash_recovery.py \
  tests/integration/v3_worker_runtime/test_worker_fencing_release_matrix.py \
  tests/integration/v3_worker_runtime/test_escalation_step_race.py \
  tests/integration/v3_worker_runtime/test_escalation_schema.py \
  tests/integration/v3_worker_runtime/test_escalation_replay_and_window.py \
  tests/integration/v3_worker_runtime/test_escalation_step.py \
  tests/integration/v3_worker_runtime/test_escalation_terminals.py \
  tests/integration/v3_worker_runtime/test_delivery_outcome_event_fencing.py \
  tests/integration/v3_worker_runtime/test_delivery_outcome_events.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/worker-runtime.xml"

# Current Queue selection/read truth must stay coherent end-to-end: CallNext
# serialization, staff recall gates, customer position and Day Board projection
# all describe the same eligible waiting population on the accepted schema head.
uv run pytest \
  tests/integration/v3_first_vertical/test_business_and_queue.py::test_concurrent_call_next_never_returns_same_entry \
  tests/integration/v3_first_vertical/test_staff_recall_projection.py \
  tests/integration/v3_first_vertical/test_customer_queue_position_triage.py \
  tests/integration/v3_first_vertical/test_day_board_recall_projection.py \
  tests/integration/v3_first_vertical/test_day_board_queue_ambiguity.py \
  tests/integration/v3_first_vertical/test_queue_session_cap_race.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/queue-current-read-truth.xml"

# S0b party registry proofs are current product truth. Keep the cédula race,
# confirm monotonicity, verification guard and shared-phone multi-match
# evidence on the accepted migration head so tenancy registry guarantees
# cannot regress silently.
uv run pytest \
  tests/integration/s0b_party_registry \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/s0b-party-registry.xml"

# Production-like HTTP/runtime journeys are current-product evidence. They run
# against current Alembic head with real app/worker runtime roles and PostgreSQL;
# they must not disappear merely because V3 historical execution was separated.
uv run pytest \
  tests/e2e \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/e2e.xml"

# These suites were introduced during V3 but protect still-current booking,
# capacity, revalidation and race guarantees. Keep them in the current-product
# gate because of the guarantees they prove, not because current architecture is
# required to remain structurally V3.
uv run pytest \
  tests/integration/v3_booking_core \
  tests/integration/v3_booking_commitments \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/booking-capacity-regression.xml"

# Patient quiet hours and released-slot recovery (audit 2026-12-01): waitlist offers are
# dispatched, never issued inside the window (deferred to its end or dropped), the «no
# vino» offers expire inside it, and one platform default clock is used everywhere.
uv run pytest \
  tests/integration/v3_reservation_lifecycle/test_waitlist_quiet_hours.py \
  tests/integration/v3_reservation_lifecycle/test_reservation_lifecycle.py \
  tests/integration/v3_reservation_lifecycle/test_reservation_lifecycle_outbox_composition.py \
  tests/integration/v3_slot_offer_recovery/test_slot_offer_recovery.py \
  tests/db/test_quiet_hours.py \
  tests/db/test_platform_default_timezone.py \
  -q -m postgres --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/patient-quiet-hours-and-slot-recovery.xml"

# Platform secret-store portability is a current technical contract. OpenBao is
# the self-hosted reference backend, but runtime code depends on the provider-
# neutral PlatformSecretStore boundary and must preserve CAS/no-secret-replay
# behavior independently of a live external service.
uv run pytest \
  tests/unit/platform/secrets/test_openbao_secret_store.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/platform-secret-store.xml"

# P7 operational safety and signing-key overlap are current product guarantees.
# Execute their mapped proofs in this gate so clone fencing, readiness,
# recovery-package generation and retiring-key verification cannot become
# dormant evidence that exists in the repository but never runs.
uv run pytest \
  tests/modules/platform/test_outbound_fence.py \
  tests/architecture/test_e2e_platform_contract.py \
  tests/modules/platform_configuration/test_readiness_deployment_facts.py \
  tests/modules/platform_configuration/test_platform_recovery_policy.py \
  tests/modules/platform_configuration/test_recovery_policy_validation.py \
  tests/unit/scripts/test_recovery_bundle.py \
  tests/unit/scripts/test_render_recovery_backup_systemd.py \
  tests/unit/scripts/test_render_native_webauthn_retention_systemd.py \
  tests/modules/booking/test_appointment_options.py \
  tests/unit/platform/security/test_appointment_option_keyring.py \
  tests/unit/test_managed_appointment_signing.py \
  tests/db/test_appointment_signing_runtime_projection.py \
  -q --tb=short --durations=20 \
  --junitxml="$ARTIFACT_DIR/p7-operational-safety.xml"

# A proof-map entry counts only when its test actually ran in this gate. This
# prevents dormant legacy files from silently satisfying current guarantees.
uv run python scripts/ci/validate_current_proof_execution.py \
  --junit-dir "$ARTIFACT_DIR" \
  --output "$ARTIFACT_DIR/proof-execution.json"
