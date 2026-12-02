from typing import cast

from request_engine.platform.security.capabilities import CapabilityDefinition

from .http_surface_administrative_configuration import ADMINISTRATIVE_CONFIGURATION_OPERATION_IDS

_OPERATION_ID_OVERRIDES = {
    # Receivables (migration 0036): operation names differ from capability keys.
    **{
        f"receivables.{name}": f"receivables_{name}"
        for name in (
            "upsert",
            "list",
            "read",
            "list_mine",
            "mark_paid",
            "cancel",
            "reminder_opt_out_set",
            "reminder_policy_read",
            "reminder_policy_replace",
            "plan_create",
            "plan_upsert",
            "plans_list",
            "plan_read",
            "plan_pause",
            "plan_resume",
            "plan_cancel",
        )
    },
    "appointments.calendar": "appointments_calendar",
    "appointments.notes.add": "appointments_note_add",
    "appointments.notes.list": "appointments_notes_list",
    "front_desk.serving_resources": "front_desk_serving_resources",
    "staff.profile.update": "staff_profile_update",
    "staff.history.list": "staff_history_list",
    "staff.representations.list": "staff_representations_list",
    "staff.representations.manage": "staff_manage_representations",
    "staff.invitation.create": "staff_invitation_create",
    "staff.invitation.list": "staff_invitation_list",
    "staff.invitation.get": "staff_invitation_get",
    "staff.invitation.resend": "staff_invitation_resend",
    "staff.invitation.revoke": "staff_invitation_revoke",
    "staff.invitation_proposal.create": "staff_invitation_proposal_create",
    "staff.invitation_proposal.list": "staff_invitation_proposal_list",
    "staff.invitation_proposal.get": "staff_invitation_proposal_get",
    "staff.invitation_proposal.approve": "staff_invitation_proposal_approve",
    "staff.invitation_proposal.reject": "staff_invitation_proposal_reject",
    "agent.list": "agent_list",
    "agent.get": "agent_get",
    "agent.representations.list": "agent_representations_list",
    "agent.representations.manage": "agent_manage_representations",
    "staff.list": "staff_list",
    "staff.get": "staff_get",
    "staff.overview": "staff_overview_get",
    "staff.authority.plan": "staff_authority_plan",
    "identity_binding.list": "identity_binding_list",
    "identity_binding.get": "identity_binding_get",
    "identity_binding.suspend": "identity_binding_suspend",
    "identity_binding.reactivate": "identity_binding_reactivate",
    "identity_binding.revoke": "identity_binding_revoke",
    "identity_link.intent_create": "identity_link_intent_create",
    "identity_link.intent_confirm": "identity_link_intent_confirm",
    "live_capacity.scope.update": "live_capacity_configure_scope_update",
    "agent.policy.replace": "agent_policy_replace",
    "live_capacity.estimate.update": "live_capacity_configure_estimate_update",
    "operational_recovery.intake_control": "operational_recovery_intake_control",
    "operational_recovery.extend_day": "operational_recovery_extend_day",
    "operational_recovery.reschedule_action": "operational_recovery_reschedule",
    "operational_recovery.replace_resource_action": "operational_recovery_replace_resource",
    "operational_recovery.communicate_impact": "operational_recovery_communicate_impact",
    "operational_copilot.tools.resources": "copilot_lookup_resources",
    "operational_copilot.tools.offerings": "copilot_lookup_offerings",
    "operational_copilot.tools.queues": "copilot_list_queues",
    "operational_copilot.tools.location_clock": "copilot_location_clock",
    "operational_copilot.tools.assignment_day_end": "copilot_assignment_day_end",
    "operational_copilot.tools.queue_intake": "copilot_queue_intake_state",
    "operational_copilot.tools.recovery_incident": "copilot_open_recovery_incident",
    "operational_copilot.tools.at_risk": "copilot_at_risk_reservations",
    "operational_copilot.tools.recovery_proposal_read": "copilot_recovery_proposal",
    "operational_copilot.tools.discovery_publication": "copilot_discovery_publication",
    "operational_copilot.tools.recovery_proposal": "copilot_propose_recovery",
    "operational_copilot.tools.recovery_execution": "copilot_execute_recovery",
    "operational_copilot.tools.recovery_intake": "copilot_set_recovery_intake",
    "operational_copilot.tools.recovery_day_extension": "copilot_extend_recovery_day",
    "operational_copilot.tools.operational_intake": "copilot_set_operational_intake",
    "operational_copilot.tools.operational_day_extension": "copilot_extend_operational_day",
    "operational_copilot.tools.discovery_publish": "copilot_publish_discovery_supply",
    "operational_copilot.tools.discovery_revoke": "copilot_revoke_discovery_publication",
    "parties.list_administrative_identifiers": "parties_list_administrative_identifiers",
    "staff.register_contact": "staff_manage_own_admin_contact_register",
    "staff.request_contact_verification": "staff_manage_own_admin_contact_request_verification",
    "organization.bootstrap": "tenancy_operational_authority_bootstrap",
    "controller_policy.adoption_request_create": "controller_policy_adoption_request_create",
    "controller_policy.adoption_request_get": "controller_policy_adoption_request_get",
    "controller_policy.adoption_request_withdraw": "controller_policy_adoption_request_withdraw",
    "catalog.manage.resource_capability": "catalog_manage_resource_capabilities",
    "catalog.manage.offering": "catalog_manage_offerings",
    "catalog.manage.offering_booking_policy": ("catalog_manage_offering_version_booking_policy"),
    "booking.manage_supply": "booking_resource_create",
    "queue.configure": "queue_service_queue_create",
    "communications.configure_channel_policy": "communications_configure_channel_policy",
    "parties.relationship_record": "parties_relationship_record",
    "parties.relationship_revoke": "parties_relationship_revoke",
    "parties.representation_grant": "parties_representation_grant",
    "parties.representation_revoke": "parties_representation_revoke",
    "parties.relationships_list": "parties_relationships_list",
    "parties.withdraw_contact_possession": "parties_withdraw_contact_possession",
    "third_party_consent.request": "third_party_consent_request",
    "third_party_consent.respond": "third_party_consent_respond",
    "third_party_consent.read": "third_party_consent_read",
    "appointments.list_mine": "appointments_list_mine",
    "appointments.overview_mine": "appointments_overview_mine",
    "third_party_consent.request_by_holder_contact": (
        "third_party_consent_request_by_holder_contact"
    ),
    "third_party_consent.list_mine": "third_party_consent_list_mine",
    "waitlist.list_mine": "waitlist_list_mine",
    # Queue turns (migration 0026, design fila).
    "queue.ticket_status": "queue_ticket_status",
    "queue.ticket_arrive": "queue_ticket_arrive",
    "queue.tickets_list_mine": "queue_tickets_list_mine",
    "queue.policy_read": "queue_service_policy_read",
    "queue.policy_update": "queue_service_policy_update",
    # F7g (migration 0031).
    "queue.place": "queue_entry_place",
    "queue.set_priority": "queue_entry_set_priority",
    "queue.return_to_waiting": "queue_entry_return_to_waiting",
    # The complete queue (ADR 0030, migration 0053).
    "queue.sessions_list": "queue_sessions_list",
    "queue.session_create": "queue_session_create",
    "queue.session_update": "queue_session_update",
    "queue.session_deactivate": "queue_session_deactivate",
    "queue.session_delay_report": "queue_session_delay_report",
    "queue.turn_issue": "queue_turn_issue",
    "queue.turn_availability": "queue_turn_availability",
    "queue.metrics_read": "queue_metrics_read",
    "communications.summary_read": "communications_summary_read",
    "parties.representation_grant_by_holder": "parties_representation_grant_by_holder",
    "parties.list_mine": "parties_list_mine",
    "parties.intake_link_issue": "parties_intake_link_issue",
    "parties.intake_links_list": "parties_intake_links_list",
    "identity_exchange.subject_profile_status": "identity_exchange_subject_profile_status",
    "identity_exchange.subject_profile_save": "identity_exchange_subject_profile_save",
    "identity_exchange.subject_profile_adopt": "identity_exchange_subject_profile_adopt",
    "identity_exchange.subject_profile_revoke": "identity_exchange_subject_profile_revoke",
    "parties.representations_list_mine": "parties_representations_list_mine",
    "parties.representation_revoke_by_holder": "parties_representation_revoke_by_holder",
    "third_party_consent.list_unanswered": "third_party_consent_list_unanswered",
    "third_party_consent.staff_review": "third_party_consent_staff_review",
    "appointments.change_subject": "appointments_change_subject",
    # Same capability, second operation (2026-11-20): correct the visit kind.
    "appointments.change_visit_kind": "appointments_change_visit_kind",
    "appointments.closure_offers_start": "appointments_closure_offers_start",
    "appointments.closure_offers_list": "appointments_closure_offers_list",
    "appointments.closure_offers_read": "appointments_closure_offers_read",
    "appointments.closure_offers_stop": "appointments_closure_offers_stop",
    "appointments.closure_offer_resolve": "appointments_closure_offer_resolve",
    "appointments.closure_offer_read": "appointments_closure_offer_read",
    "appointments.closure_offer_accept": "appointments_closure_offer_accept",
    "appointments.closure_offer_decline": "appointments_closure_offer_decline",
    # Notification preferences (migration 0041): registered under their operationIds.
    **{
        name: name
        for name in (
            "communications_preferences_list_mine",
            "communications_preference_set_mine",
            "communications_preferences_read",
            "communications_preference_set",
        )
    },
}


def operation_contract(openapi: dict[str, object], *, path: str, method: str) -> dict[str, object]:
    paths_value = openapi.get("paths")
    assert isinstance(paths_value, dict)
    path_value = cast(dict[str, object], paths_value)[path]
    assert isinstance(path_value, dict)
    operation_value = cast(dict[str, object], path_value)[method.lower()]
    assert isinstance(operation_value, dict)
    return cast(dict[str, object], operation_value)


def header_parameters(operation: dict[str, object]) -> dict[str, bool]:
    parameters_value = operation.get("parameters", [])
    assert isinstance(parameters_value, list)
    headers: dict[str, bool] = {}
    for parameter_value in cast(list[object], parameters_value):
        assert isinstance(parameter_value, dict)
        parameter = cast(dict[str, object], parameter_value)
        if parameter.get("in") != "header":
            continue
        name = parameter.get("name")
        required = parameter.get("required", False)
        assert isinstance(name, str)
        assert isinstance(required, bool)
        headers[name.lower()] = required
    return headers


def expected_operation_id(name: str, definition: CapabilityDefinition) -> str:
    if name in ADMINISTRATIVE_CONFIGURATION_OPERATION_IDS:
        return name
    if name in {
        "integration.list",
        "integration.read",
        "integration.credential.rotate",
        "integration.activate.command",
        "integration.suspend.command",
        "integration.revoke.command",
    }:
        return name.replace(".", "_")
    return _OPERATION_ID_OVERRIDES.get(name, definition.key.replace(".", "_"))
