from .http_surface import (
    PROBE_UUID,
    PROBE_UUID_2,
    HttpProbe,
    PublicHttpOperation,
    TenantIsolationMode,
)

_CONTACT = f"/v1/parties/{PROBE_UUID}/contact-points/{PROBE_UUID_2}"
_VALID_UNTIL = "2035-01-01T00:00:00+00:00"

# Third-party identity (F1). Tenant/holder authority, possession, exact scope and
# consent semantics are proven in tests/e2e/test_third_party_authority_http.py and
# tests/db/test_party_third_party_authority.py; this registry classifies the public
# surface for the shared unauthenticated and missing-grant matrices.
THIRD_PARTY_HTTP_OPERATIONS: tuple[PublicHttpOperation, ...] = (
    PublicHttpOperation(
        "parties.classify_contact_point",
        "POST",
        "/v1/parties/{party_id}/contact-points/{contact_point_id}/classify",
        "parties.classify_contact_point",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"{_CONTACT}/classify", body={"role": "alternate", "belongs_to_party_id": None}),
    ),
    PublicHttpOperation(
        "parties.verify_contact_possession",
        "POST",
        "/v1/parties/{party_id}/contact-points/{contact_point_id}/verify-possession",
        "parties.verify_contact_possession",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"{_CONTACT}/verify-possession", body={"provenance_reference": "probe"}),
    ),
    PublicHttpOperation(
        "parties.withdraw_contact_possession",
        "POST",
        "/v1/parties/{party_id}/contact-points/{contact_point_id}/withdraw-possession",
        "parties.verify_contact_possession",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"{_CONTACT}/withdraw-possession", body={"reason": "probe"}),
    ),
    PublicHttpOperation(
        "parties.relationship_record",
        "POST",
        "/v1/parties/{party_id}/relationships",
        "parties.manage_relationships",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/parties/{PROBE_UUID}/relationships",
            body={
                "related_party_id": PROBE_UUID_2,
                "kind": "guardian",
                "source": "staff_verified_document",
                "provenance_reference": "probe",
            },
        ),
    ),
    PublicHttpOperation(
        "parties.relationship_revoke",
        "POST",
        "/v1/parties/{party_id}/relationships/{relationship_id}/revoke",
        "parties.manage_relationships",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/parties/{PROBE_UUID}/relationships/{PROBE_UUID_2}/revoke",
            body={"reason": "probe"},
        ),
    ),
    PublicHttpOperation(
        "parties.representation_grant",
        "POST",
        "/v1/parties/{party_id}/representations",
        "parties.manage_representations",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/parties/{PROBE_UUID}/representations",
            body={
                "representative_party_id": PROBE_UUID_2,
                "scopes": ["appointments.book"],
                "authority_kind": "guardian",
                "grant_source": "staff_verified_document",
                "provenance_reference": "probe",
                "valid_until": _VALID_UNTIL,
            },
        ),
    ),
    PublicHttpOperation(
        "parties.representation_revoke",
        "POST",
        "/v1/parties/{party_id}/representations/{representation_id}/revoke",
        "parties.manage_representations",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/parties/{PROBE_UUID}/representations/{PROBE_UUID_2}/revoke",
            body={"reason": "probe"},
        ),
    ),
    PublicHttpOperation(
        "parties.relationships_list",
        "GET",
        "/v1/parties/{party_id}/relationships",
        "parties.read_relationships",
        False,
        False,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"/v1/parties/{PROBE_UUID}/relationships"),
    ),
    PublicHttpOperation(
        "third_party_consent.request",
        "POST",
        "/v1/third-party-consent-requests",
        "requests.request_third_party_consent",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            "/v1/third-party-consent-requests",
            body={
                "reservation_id": PROBE_UUID,
                "expected_reservation_revision": 1,
                "action": "cancel",
                "requester_display_name": "Probe",
            },
        ),
    ),
    PublicHttpOperation(
        "third_party_consent.respond",
        "POST",
        "/v1/third-party-consent-requests/{consent_request_id}/respond",
        "requests.respond_third_party_consent",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/third-party-consent-requests/{PROBE_UUID}/respond",
            body={"response": "accepted", "expected_revision": 1},
        ),
    ),
    PublicHttpOperation(
        "third_party_consent.read",
        "GET",
        "/v1/third-party-consent-requests/{consent_request_id}",
        "requests.read_third_party_consent",
        False,
        False,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"/v1/third-party-consent-requests/{PROBE_UUID}"),
    ),
)
