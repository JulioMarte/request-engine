from __future__ import annotations

from typing import TYPE_CHECKING

from .http_isolation_probe_flows_s0b import foreign_request as _s0b_request
from .http_isolation_probe_flows_s0c import foreign_request as _s0c_request
from .http_isolation_probe_flows_s5 import QUEUE_DAY_OPERATIONS
from .http_isolation_probe_flows_s5 import foreign_request as _s5_request
from .http_surface import PublicHttpOperation

if TYPE_CHECKING:
    from .http_isolation_probes import ForeignObjects
    from .tenant_sandbox import TenantSandbox

_S0C_OPERATIONS = frozenset(
    {
        "parties.add_administrative_identifier",
        "parties.list_administrative_identifiers",
        "parties.lookup_administrative_identifier",
    }
)


def foreign_request(
    operation: PublicHttpOperation,
    actor: TenantSandbox,
    foreign: TenantSandbox,
    objects: ForeignObjects,
) -> tuple[str, dict[str, str], dict[str, object] | None, int]:
    name = operation.name
    if (
        name
        in {
            "queue.operator_select",
            "queue.recall_hold",
            "queue.skip",
            "queue.release_recall_hold",
            "queue.place",
            "queue.set_priority",
            "queue.return_to_waiting",
        }
        or name in QUEUE_DAY_OPERATIONS
    ):
        return _s5_request(operation, actor, foreign, objects)
    if name == "queue.list":
        return "/v1/queues", {}, None, 200
    if name == "queue.join":
        return (
            f"/v1/queues/{actor.queue_id}/join",
            {},
            {"subject_party_id": str(foreign.party_id), "offering_id": str(actor.offering_id)},
            422,
        )
    if name == "queue.status":
        return (
            f"/v1/queues/{foreign.queue_id}/status",
            {"subject_party_id": str(actor.party_id)},
            None,
            404,
        )
    if name == "queue.leave":
        return (
            f"/v1/queues/{foreign.queue_id}/entries/{objects.queue_entry_id}/leave",
            {},
            {"expected_revision": objects.queue_entry_revision, "reason": "cross tenant"},
            404,
        )
    if name == "queue.ticket_status":
        return f"/v1/queue-entries/{objects.queue_entry_id}/ticket", {}, None, 404
    if name == "queue.ticket_arrive":
        return (
            f"/v1/queue-entries/{objects.queue_entry_id}/arrive",
            {},
            {"expected_revision": objects.queue_entry_revision},
            404,
        )
    if name == "queue.tickets_list_mine":
        # Contextual: without the sender attestation nothing is listed (400).
        return "/v1/queue-tickets/mine", {}, None, 400
    if name == "queue.policy_read":
        return f"/v1/queues/{foreign.queue_id}/policy", {}, None, 404
    if name == "queue.policy_update":
        return (
            f"/v1/queues/{foreign.queue_id}/policy",
            {},
            {
                "ordering": "arrival",
                "remote_tickets": True,
                "on_site_reserved_percent": 30,
                "max_tickets_per_contact_per_day": 2,
                "missed_turn": "keep_place",
                "approaching_ahead_present": 2,
                "approaching_lead_minutes": 45,
                "max_auto_notices_per_ticket": 4,
                "expected_revision": 0,
            },
            404,
        )
    if name == "queue.call_next":
        return f"/v1/queues/{foreign.queue_id}/call-next", {}, None, 404
    if name == "waitlist.join":
        return (
            "/v1/waitlist",
            {},
            {"offering_id": str(actor.offering_id), "subject_party_id": str(foreign.party_id)},
            422,
        )
    if name == "waitlist.read":
        return f"/v1/waitlist/{objects.waitlist_entry_id}", {}, None, 404
    if name == "waitlist.leave":
        return (
            f"/v1/waitlist/{objects.waitlist_entry_id}/leave",
            {},
            {"expected_revision": objects.waitlist_revision, "reason": "cross tenant"},
            404,
        )
    if name == "requests.submit":
        return (
            f"/v1/requests/definitions/{foreign.request_key}/submit",
            {},
            {"definition_version": 1, "payload": {"message": "cross tenant"}},
            404,
        )
    if name == "requests.read":
        return f"/v1/requests/{objects.request_id}", {}, None, 404
    if name == "requests.cancel":
        return (
            f"/v1/requests/{objects.request_id}/cancel",
            {},
            {"reason": "cross tenant", "expected_revision": objects.request_revision},
            404,
        )
    if name == "reminders.create":
        return (
            "/v1/reminders",
            {},
            {
                "subject_party_id": str(foreign.party_id),
                "purpose": "medication_reminder",
                "timezone": "America/Santo_Domingo",
                "daily_times": ["08:00:00"],
                "channel_policy": {
                    "channels": ["email"],
                    "provider_key": "provider-a",
                },
                "template_key": "medication-reminder",
                "template_version": 1,
            },
            403,
        )
    if name == "reminders.read":
        return f"/v1/reminders/{objects.reminder_plan_id}", {}, None, 404
    if name == "reminders.cancel":
        return (
            f"/v1/reminders/{objects.reminder_plan_id}/cancel",
            {},
            {"expected_revision": objects.reminder_revision, "reason": "cross tenant"},
            404,
        )
    if name in _S0C_OPERATIONS:
        return _s0c_request(operation, actor, foreign, objects)
    if name.startswith("parties.") or name.startswith("staff."):
        return _s0b_request(operation, actor, foreign, objects)
    raise AssertionError(f"missing tenant probe for {name}")
