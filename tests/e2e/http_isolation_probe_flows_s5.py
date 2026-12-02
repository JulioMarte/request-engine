from __future__ import annotations

from typing import TYPE_CHECKING

from .http_surface import PublicHttpOperation

if TYPE_CHECKING:
    from .http_isolation_probes import ForeignObjects
    from .tenant_sandbox import TenantSandbox


def foreign_request(
    operation: PublicHttpOperation,
    actor: TenantSandbox,
    foreign: TenantSandbox,
    objects: ForeignObjects,
) -> tuple[str, dict[str, str], dict[str, object] | None, int]:
    queue_day = _queue_day_request(operation, actor, foreign)
    if queue_day is not None:
        return queue_day
    if operation.name == "queue.operator_select":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/operator-select",
            {},
            {"reason": "urgent", "expected_revision": objects.queue_entry_revision},
            404,
        )
    if operation.name == "queue.recall_hold":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/recall-hold",
            {},
            {
                "condition_kind": "until_customer_initiates",
                "expected_revision": objects.queue_entry_revision,
                "reason": "cross tenant",
            },
            404,
        )
    if operation.name == "queue.skip":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/skip",
            {},
            {"reason": "no_response", "expected_revision": objects.queue_entry_revision},
            404,
        )
    if operation.name == "queue.release_recall_hold":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/recall-hold/release",
            {},
            {
                "hold_id": str(objects.queue_entry_id),
                "expected_revision": objects.queue_entry_revision,
            },
            404,
        )
    if operation.name == "queue.place":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/place",
            {},
            {"before_queue_entry_id": None, "expected_revision": objects.queue_entry_revision},
            404,
        )
    if operation.name == "queue.set_priority":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/priority",
            {},
            {"priority": "urgent", "expected_revision": objects.queue_entry_revision},
            404,
        )
    if operation.name == "queue.return_to_waiting":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/return-to-waiting",
            {},
            {"placement": "keep_place", "expected_revision": objects.queue_entry_revision},
            404,
        )
    raise AssertionError(f"unsupported S5 isolation probe for {operation.name}")


# ADR 0030: another tenant's queue is not found; another tenant's patient is not usable.
QUEUE_DAY_OPERATIONS = frozenset(
    {
        "queue.sessions_list",
        "queue.session_create",
        "queue.session_update",
        "queue.session_deactivate",
        "queue.session_delay_report",
        "queue.turn_issue",
        "queue.turn_availability",
        "queue.metrics_read",
    }
)


def _queue_day_request(
    operation: PublicHttpOperation, actor: TenantSandbox, foreign: TenantSandbox
) -> tuple[str, dict[str, str], dict[str, object] | None, int] | None:
    queue = foreign.queue_id
    session: dict[str, object] = {
        "display_name": "Mañana",
        "iso_weekdays": [1],
        "starts_at": "08:00",
    }
    probes: dict[str, tuple[str, dict[str, object] | None, int]] = {
        "queue.sessions_list": (f"/v1/queues/{queue}/sessions", None, 404),
        "queue.session_create": (f"/v1/queues/{queue}/sessions", session, 404),
        "queue.session_update": (
            f"/v1/queues/{queue}/sessions/{foreign.party_id}",
            {**session, "expected_revision": 1},
            404,
        ),
        "queue.session_deactivate": (
            f"/v1/queues/{queue}/sessions/{foreign.party_id}/deactivate",
            {"expected_revision": 1},
            404,
        ),
        "queue.session_delay_report": (
            f"/v1/queues/{queue}/delays",
            {"service_date": "2099-01-01", "starts_at_local": "10:00"},
            404,
        ),
        # The actor's own queue with the other tenant's patient.
        "queue.turn_issue": (
            f"/v1/queues/{actor.queue_id}/turns",
            {"subject_party_id": str(foreign.party_id)},
            422,
        ),
        "queue.turn_availability": (f"/v1/queues/{queue}/turn-availability", None, 404),
        "queue.metrics_read": (f"/v1/queues/{queue}/metrics", None, 404),
    }
    probe = probes.get(operation.name)
    if probe is None:
        return None
    path, body, expected = probe
    return path, {}, body, expected
