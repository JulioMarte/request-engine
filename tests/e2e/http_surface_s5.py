from .http_surface import PROBE_UUID, HttpProbe, PublicHttpOperation, TenantIsolationMode

S5_HTTP_OPERATIONS: tuple[PublicHttpOperation, ...] = (
    PublicHttpOperation(
        "queue.operator_select",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/operator-select",
        "queue.operator_select",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/operator-select",
            body={"reason": "urgent", "expected_revision": 1},
        ),
    ),
    PublicHttpOperation(
        "queue.recall_hold",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/recall-hold",
        "queue.recall_hold",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/recall-hold",
            body={
                "condition_kind": "until_customer_initiates",
                "expected_revision": 1,
                "reason": "stepped out",
            },
        ),
    ),
    PublicHttpOperation(
        "queue.skip",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/skip",
        "queue.skip",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/skip",
            body={"reason": "no_response", "expected_revision": 1},
        ),
    ),
    PublicHttpOperation(
        "queue.release_recall_hold",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/recall-hold/release",
        "queue.release_recall_hold",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/recall-hold/release",
            body={"hold_id": str(PROBE_UUID), "expected_revision": 1},
        ),
    ),
    # F7g (migration 0031): desk placement and priority kinds.
    PublicHttpOperation(
        "queue.place",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/place",
        "queue.place",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/place",
            body={"before_queue_entry_id": None, "expected_revision": 1},
        ),
    ),
    PublicHttpOperation(
        "queue.set_priority",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/priority",
        "queue.set_priority",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/priority",
            body={"priority": "urgent", "expected_revision": 1},
        ),
    ),
    PublicHttpOperation(
        "queue.return_to_waiting",
        "POST",
        "/v1/queue-entries/{queue_entry_id}/return-to-waiting",
        "queue.return_to_waiting",
        True,
        True,
        TenantIsolationMode.NOT_FOUND,
        HttpProbe(
            f"/v1/queue-entries/{PROBE_UUID}/return-to-waiting",
            body={"placement": "keep_place", "expected_revision": 1},
        ),
    ),
)
