"""Classify owner configuration discovery and Request-definition Commands."""

from .http_surface import PROBE_UUID, HttpProbe, PublicHttpOperation, TenantIsolationMode

_READS = (
    (
        "catalog_location_configuration_list",
        "/v1/catalog/locations/configuration",
        "catalog.read_configuration",
        True,
        False,
    ),
    (
        "catalog_location_configuration_read",
        "/v1/catalog/locations/{location_id}/configuration",
        "catalog.read_configuration",
        True,
        True,
    ),
    (
        "catalog_location_hours_exception_list",
        "/v1/catalog/locations/{location_id}/hours-exceptions",
        "catalog.read_configuration",
        True,
        True,
    ),
    (
        "catalog_offering_configuration_list",
        "/v1/catalog/offerings/configuration",
        "catalog.read_configuration",
        True,
        False,
    ),
    (
        "catalog_offering_configuration_read",
        "/v1/catalog/offerings/{offering_id}/configuration",
        "catalog.read_configuration",
        True,
        True,
    ),
    (
        "queue_service_queue_configuration_list",
        "/v1/queues/configuration",
        "queue.read_configuration",
        True,
        False,
    ),
    (
        "queue_service_queue_configuration_read",
        "/v1/queues/configuration/{queue_id}",
        "queue.read_configuration",
        True,
        True,
    ),
    ("booking_resource_list", "/v1/booking/resources", "booking.read_supply", True, False),
    (
        "booking_resource_exception_list",
        "/v1/booking/resources/{resource_id}/exceptions",
        "booking.read_supply",
        True,
        False,
    ),
    (
        "catalog_offering_version_configuration_read",
        "/v1/catalog/offering-versions/{offering_version_id}/configuration",
        "catalog.read_configuration",
        True,
        True,
    ),
    (
        "catalog_resource_capabilities_list",
        "/v1/catalog/resource-capabilities",
        "catalog.read_configuration",
        False,
        False,
    ),
    (
        "communications_channel_policy_get",
        "/v1/communications/channel-policies/{purpose}",
        "communications.read_configuration",
        True,
        False,
    ),
    (
        "booking_context_terms_list",
        "/v1/operations/context-terms",
        "booking.read_supply",
        True,
        False,
    ),
    (
        "booking_resource_assignment_list",
        "/v1/operations/resource-assignments",
        "booking.read_supply",
        True,
        False,
    ),
    (
        "booking_resource_assignment_availability_list",
        "/v1/operations/resource-assignments/{assignment_id}/availability",
        "booking.read_supply",
        True,
        False,
    ),
    (
        "booking_resource_assignment_exception_list",
        "/v1/operations/resource-assignments/{assignment_id}/exceptions",
        "booking.read_supply",
        True,
        False,
    ),
    (
        "request_definitions_list",
        "/v1/request-definitions",
        "requests.read_definitions",
        False,
        False,
    ),
    (
        "request_definition_read",
        "/v1/request-definitions/{definition_id}",
        "requests.read_definitions",
        False,
        True,
    ),
    ("requests_list_inbox", "/v1/requests", "requests.read_inbox", False, False),
    (
        "communications_quiet_hours_get",
        "/v1/communications/quiet-hours",
        "communications.read_configuration",
        True,
        False,
    ),
    (
        "communications_purposes_list",
        "/v1/communications/purposes",
        "communications.read_configuration",
        False,
        False,
    ),
    (
        "communications_delivery_settings_read",
        "/v1/communications/delivery-settings",
        "communications.read_configuration",
        True,
        False,
    ),
)


def _read(name: str, path: str, capability: str, party: bool, detail: bool) -> PublicHttpOperation:
    probe = path.replace("{purpose}", "appointment_confirmation")
    for parameter in (
        "resource_id",
        "offering_version_id",
        "assignment_id",
        "definition_id",
        "location_id",
        "offering_id",
        "queue_id",
    ):
        probe = probe.replace("{" + parameter + "}", PROBE_UUID)
    return PublicHttpOperation(
        name,
        "GET",
        path,
        capability,
        False,
        False,
        TenantIsolationMode.NOT_FOUND if detail else TenantIsolationMode.FILTERED,
        HttpProbe(probe, query=(("authority_party_id", PROBE_UUID),) if party else ()),
    )


ADMINISTRATIVE_CONFIGURATION_HTTP_OPERATIONS = tuple(_read(*row) for row in _READS) + (
    PublicHttpOperation(
        "communications_configure_quiet_hours",
        "PUT",
        "/v1/communications/quiet-hours",
        "communications.configure",
        True,
        True,
        TenantIsolationMode.CONTEXTUAL,
        HttpProbe(
            "/v1/communications/quiet-hours",
            body={
                "authority_party_id": PROBE_UUID,
                "enabled": True,
                "local_start": "21:00",
                "local_end": "07:00",
                "expected_revision": 0,
            },
        ),
    ),
    PublicHttpOperation(
        "communications_delivery_settings_replace",
        "PUT",
        "/v1/communications/delivery-settings",
        "communications.configure",
        True,
        True,
        TenantIsolationMode.CONTEXTUAL,
        HttpProbe(
            "/v1/communications/delivery-settings",
            body={
                "authority_party_id": PROBE_UUID,
                "channels": {"voice": {"enabled": True}},
                "expected_revision": 0,
            },
        ),
    ),
    PublicHttpOperation(
        "agent_credential_rotate",
        "POST",
        "/v1/agents/{agent_principal_id}/credentials:rotate",
        "agent.manage_authority",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/agents/{PROBE_UUID}/credentials:rotate",
            body={
                "expected_authority_revision": 1,
                "credential_expires_at": "2099-01-01T00:00:00Z",
                "provenance_reference": "classification-proof",
            },
        ),
    ),
    PublicHttpOperation(
        "queue_service_queue_set_active",
        "POST",
        "/v1/queues/{queue_id}:set-active",
        "queue.configure",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queues/{PROBE_UUID}:set-active",
            body={"authority_party_id": PROBE_UUID, "expected_revision": 1, "active": False},
        ),
    ),
    # Waiting-room screen (0060): screen settings and the PII-free display read.
    PublicHttpOperation(
        "queue_display_settings_set",
        "PUT",
        "/v1/queues/{queue_id}/display-settings",
        "queue.configure",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queues/{PROBE_UUID}/display-settings",
            body={
                "authority_party_id": PROBE_UUID,
                "expected_revision": 1,
                "resource_id": None,
                "display_code": "B",
                "room_label": "Consultorio 3",
                "ticket_numbering": "per_day",
                "display_names": "none",
            },
        ),
    ),
    PublicHttpOperation(
        "queue_display_read",
        "GET",
        "/v1/queues/{queue_id}/display",
        "queue.display_read",
        False,
        False,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"/v1/queues/{PROBE_UUID}/display"),
    ),
    PublicHttpOperation(
        "request_definition_create",
        "POST",
        "/v1/request-definitions",
        "requests.create_definition",
        True,
        True,
        TenantIsolationMode.CONTEXTUAL,
        HttpProbe(
            "/v1/request-definitions",
            body={
                "authority_party_id": PROBE_UUID,
                "request_key": "classification-proof",
                "display_name": "Classification proof",
                "input_schema": {"type": "object"},
            },
        ),
    ),
    PublicHttpOperation(
        "request_definition_version_publish",
        "POST",
        "/v1/request-definitions/{definition_id}/versions",
        "requests.publish_definition_version",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/request-definitions/{PROBE_UUID}/versions",
            body={
                "authority_party_id": PROBE_UUID,
                "expected_revision": 1,
                "input_schema": {"type": "object"},
            },
        ),
    ),
    PublicHttpOperation(
        "request_definition_set_active",
        "POST",
        "/v1/request-definitions/{definition_id}:set-active",
        "requests.set_definition_active",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/request-definitions/{PROBE_UUID}:set-active",
            body={
                "authority_party_id": PROBE_UUID,
                "expected_revision": 1,
                "active": False,
            },
        ),
    ),
)

ADMINISTRATIVE_CONFIGURATION_OPERATION_IDS = frozenset(
    operation.name for operation in ADMINISTRATIVE_CONFIGURATION_HTTP_OPERATIONS
)
