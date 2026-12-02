# Staff acting through the business agent (delegated mode, E1)

Status: **implemented in the engine** (migration `0035_staff_delegation_via_agent`).
Product design: `request-engine-app/docs/planes/agente-de-equipo-y-cobros.md` §0-§2, §4
(owner, 2026-11-12). Guarantee: `INV-STAFF-DELEGATION-001`. Proof:
`tests/e2e/test_staff_delegation_via_agent_http.py`.

## The rule

The business AGENT has no staff powers of its own. When a staff member (owner,
administración, recepción, profesional…) asks it for something, the agent calls the
engine with its own workload token **plus** `X-RE-Delegation-ID: <that person's
delegation>`. For that request:

```text
effective = delegation.allowed_capabilities
          ∩ the delegator's CURRENT active operational grants
          ∩ agent policy allowed − denied            (owner's knob over the agent)
risk      ≤ agent policy risk_ceiling, never authority_change
```

* The agent's own standing grants are **replaced**, never unioned.
* Removing a capability from the person (role change in the panel) removes it from the
  very next delegated request; deactivating the person, revoking or expiring the
  delegation fails closed.
* Owner checks evaluate the **delegator**: operational Representations
  (`operations.manage_profile|supply|terms` of the business Party), the principal's own
  Party Representation in subject authority, the standing-grant re-checks some
  configuration commands perform inside their transaction
  (`require_current_tenant_capability`, which additionally re-reads the delegation row),
  and `authority_read_self` (it returns the delegator's `principal_id` and
  Representations).
* HUMAN-staff-only operations admit a delegated agent as that staff member:
  `appointments_change_subject` (decision: allowed only when the person holds
  `appointments.change_subject`; the audit names both), `appointments_change_visit_kind`
  (same capability and rule), `appointments_closure_offers_stop`,
  `appointments_closure_offer_resolve`, and `appointments_closure_offers_start` runs in
  operator mode (no `authority_party_id` needed). The bare agent still gets
  `403 human_staff_required`.

## Creating a delegation (each person, with their own session)

`POST /v1/delegations` (`delegation_create`, capability `delegation.create`, HUMAN only,
`Idempotency-Key` required):

```json
{
  "delegate_principal_id": "<business AGENT principal>",
  "purpose": "staff_whatsapp",
  "allowed_capabilities": ["queue.staff_read", "queue.call_next", "..."],
  "not_before": "2026-11-12T12:00:00Z",
  "expires_at": "2027-02-10T12:00:00Z",
  "provenance_reference": "panel: Conectar mi WhatsApp"
}
```

→ `201 {"delegation_id", "revision"}`. Ceiling: every listed capability must be an
**operational** capability the person holds **active** right now. When the delegate is
a tenant AGENT and the delegator a HUMAN, `delegable` is not required (staff grants are
written non-delegable); for any other delegate the original delegable-only ceiling
stays. Beyond the ceiling → `403 delegation_forbidden`; unknown/non-operational keys →
`422 delegation_input_invalid`. Revoke: `POST /v1/delegations/{id}/revoke` (`delegation_revoke`,
`{"expected_revision", "provenance_reference"}`).

**App requirement:** the role presets must include `delegation.create` and
`delegation.revoke` (tenant control; the owner holds both delegable since v1) or a
staff member cannot connect. The owner's v17 policy already has everything else.

## Errors under the header

| case | status / code |
|---|---|
| malformed id, unknown in this tenant, another tenant's, expired, revoked, delegator no longer an active HUMAN | `403 delegation_invalid` |
| delegation names another principal | `403 delegation_invalid` |
| a HUMAN (not an AGENT) sends the header | `403 delegation_invalid` |
| capability not in the intersection | `403 capability_required` |
| capability outside the agent policy | `403 agent_policy_denied` |
| risk above the policy ceiling / unclassified | `403 agent_risk_denied` |
| Representation missing for the delegator | `403 operational_authority_required` |

## Front-desk floor commands (delegated-only risk classes)

These stay unclassified (denied) for the agent on its own authority and are admissible
only under a delegation (`platform/security/delegated_execution.py`):

| capability | operationIds | delegated risk |
|---|---|---|
| `queue.configure` | `queue_service_queue_create`, `queue_service_queue_set_active` | reversible_write |
| `queue.call_next` | `queue_call_next` | reversible_write |
| `queue.return_to_waiting` | `queue_entry_return_to_waiting` | reversible_write |
| `queue.skip` | `queue_skip` | reversible_write |
| `queue.operator_select` | `queue_operator_select` | reversible_write |
| `queue.mark_no_show` | `queue_mark_no_show` | external_commitment |
| `service_session.start` | `service_session_start` | reversible_write |
| `service_session.complete` | `service_session_complete` | external_commitment |
| `communications.configure` | `communications_configure_quiet_hours`, `communications_configure_channel_policy` | reversible_write |

`operation_catalog_list_authorized` (`GET /v1/operation-catalog`) with the header lists
exactly what that person can do through the agent — use it for the effective tool set.
The MCP gateway (`POST /mcp`) forwards `X-RE-Delegation-ID` to every `tools/call`
loopback request, which re-resolves it like a direct call (forwarding is not covered by a
dedicated test yet; direct HTTP is).
`service_session.*`, `live_capacity.*`, `workload.*`, `reminders.*`,
`discovery.manage` and `requests.review_third_party_consent` stay unclassified
(not part of this phase).

## Operations staff need (agent contract subset)

Configure a location from scratch (owner/administración; `authority_party_id` = the
business Party from `authority_read_self`):
`catalog_location_create`, `catalog_location_update`, `catalog_location_hours_replace`,
`catalog_location_hours_exception_upsert`, `catalog_location_hours_exception_deactivate`,
`catalog_location_contacts_update`, `catalog_organization_holidays_replace`,
`catalog_organization_holidays_remove`, `catalog_location_configuration_list|read`,
`catalog_location_hours_exception_list`, `tenancy_organization_profile_update`,
`tenancy_organization_contacts_replace`, `catalog_manage_resource_capabilities`,
`catalog_resource_capabilities_list`, `booking_resource_create`,
`booking_resource_update`, `booking_resource_capabilities_replace`,
`booking_resource_exception_set`, `booking_resource_list`,
`booking_resource_exception_list`, `booking_resource_assignment_create`,
`booking_resource_assignment_availability_replace`,
`booking_resource_assignment_exception_set`, `booking_resource_assignment_retire`,
`booking_resource_assignment_list`, `booking_resource_assignment_availability_list`,
`booking_resource_assignment_exception_list`, `catalog_manage_offerings`,
`catalog_offering_update`, `catalog_offering_version_supersede`,
`catalog_manage_offering_version_booking_policy`,
`catalog_offering_booking_terms_configure` (price), `booking_context_terms_configure`,
`booking_context_terms_supersede`, `booking_context_terms_list`,
`catalog_offering_configuration_list|read`, `catalog_offering_version_configuration_read`,
`queue_service_queue_create`, `queue_service_queue_set_active`,
`queue_service_policy_update`, `queue_service_policy_read`,
`queue_service_queue_configuration_list|read`, `communications_configure_quiet_hours`,
`communications_quiet_hours_get`, `onboarding_read`, `business_get_info`.

Appointments as staff: `appointments_find_slots`, `appointments_book`,
`appointments_reschedule`, `appointments_cancel` (business change: `patient_reason`
allowed), `appointments_change_subject`, `appointments_change_visit_kind`,
`appointments_read`, `appointments_day_board`,
`appointments_calendar`, `appointments_note_add`, `appointments_confirm_attendance`,
`queue_check_in` (arrival, with `reservation_id`), `queue_mark_no_show`,
`parties_register`, `parties_lookup`.

Queue staff: `queue_list`, `queue_staff_read`, `queue_check_in`, `queue_call_next`,
`queue_entry_return_to_waiting`, `queue_entry_place`, `queue_entry_set_priority`,
`queue_skip`, `queue_operator_select`, `queue_recall_hold`, `queue_release_recall_hold`.

Closures: `catalog_location_hours_exception_upsert` (closed day),
`booking_resource_exception_set` (provider away), `appointments_closure_offers_start`,
`appointments_closure_offers_list|read`, `appointments_closure_offers_stop`,
`appointments_closure_offer_resolve`.

Effective tools / identity: `authority_read_self` (`GET /v1/me/authority`),
`operation_catalog_list_authorized` (`GET /v1/operation-catalog`), `delegation_create`
and `delegation_revoke` are panel (HUMAN) operations, never agent tools.

Nothing needed was missing: every operation above already existed and is
agent-classified, except the seven floor/configuration capabilities in the table above,
which are now admissible only under a delegation. No standing authority was created.

## Audit

`set_actor_context` writes `request_engine.delegation_id`; a BEFORE INSERT trigger on
`audit_records` (`audit_record_delegation_provenance`) reads the delegation row (it
must name the authenticated AGENT in this tenant, else `42501`) and adds
`delegation_id` and `delegator_principal_id` to `correlation_data`.
`actor_principal_id` stays the AGENT (who executed); the delegator is who decided.

## Not done / limits

* The agent policy is one ceiling for both modes (patients and team). An owner who wants
  the team agent to cancel must allow `appointments.cancel` in the policy; patients still
  need holder authority to touch an appointment.
* Approval codes («sí P17»), staff links and the team group are app/agent work (A1/G1).
* Lifecycle rows such as `reservation_subject_changes.changed_by_principal_id` record the
  AGENT; the delegator is in the audit record of the same transaction.
