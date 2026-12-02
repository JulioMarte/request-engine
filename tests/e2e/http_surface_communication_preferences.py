from .http_surface import PROBE_UUID, HttpProbe, PublicHttpOperation, TenantIsolationMode

# Notification preferences and consent (migration 0041, policy v19, design N2). Holder
# and staff authority, transactional refusal, step-fire and dispatch effects and
# cross-tenant isolation are proven in tests/e2e/test_communication_preferences_http.py;
# this registry classifies the public surface for the shared matrices.
COMMUNICATION_PREFERENCE_HTTP_OPERATIONS: tuple[PublicHttpOperation, ...] = (
    PublicHttpOperation(
        "communications_preferences_list_mine",
        "GET",
        "/v1/communications/preferences/mine",
        "communications.preferences_read_own",
        False,
        False,
        TenantIsolationMode.FILTERED,
        HttpProbe("/v1/communications/preferences/mine"),
    ),
    PublicHttpOperation(
        "communications_preference_set_mine",
        "PUT",
        "/v1/communications/preferences/mine/{category}",
        "communications.preferences_set_own",
        True,
        True,
        TenantIsolationMode.CONTEXTUAL,
        HttpProbe("/v1/communications/preferences/mine/billing", body={"opted_in": False}),
    ),
    PublicHttpOperation(
        "communications_preferences_read",
        "GET",
        "/v1/communications/parties/{party_id}/preferences",
        "communications.preferences_read",
        False,
        False,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(f"/v1/communications/parties/{PROBE_UUID}/preferences"),
    ),
    PublicHttpOperation(
        "communications_preference_set",
        "PUT",
        "/v1/communications/parties/{party_id}/preferences/{category}",
        "communications.preferences_manage",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/communications/parties/{PROBE_UUID}/preferences/billing",
            body={"opted_in": False},
        ),
    ),
)
