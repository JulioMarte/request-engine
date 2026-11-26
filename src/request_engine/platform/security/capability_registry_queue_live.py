from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    RevisionPolicy,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

LIVE_QUEUE_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    query_capability(
        "queue.list",
        CapabilityExposure.PUBLIC,
        "List active service queues.",
        legacy_aliases=frozenset({"queue.read"}),
    ),
    query_capability(
        "queue.read_configuration",
        CapabilityExposure.OPERATOR,
        "Read bounded service queue configuration and revisions.",
    ),
    command_capability(
        "queue.join",
        CapabilityExposure.PUBLIC,
        "Join a service queue for an authorized subject Party.",
        party_scope="queue.join",
        override_capability="queue.subject_override",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    query_capability(
        "queue.status",
        CapabilityExposure.PUBLIC,
        "Read queue status for an authorized subject Party.",
        party_scope="queue.manage",
        override_capability="queue.subject_override",
        legacy_aliases=frozenset({"queue.read"}),
    ),
    command_capability(
        "queue.leave",
        CapabilityExposure.PUBLIC,
        "Leave a service queue for an authorized subject Party.",
        revision=RevisionPolicy.REQUIRED,
        party_scope="queue.manage",
        override_capability="queue.subject_override",
        # The subject's own exit from a queue it joined (queue.join is low_impact_write).
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "queue.read_own",
        CapabilityExposure.PUBLIC,
        "List the active turns of the channel-attested holder (number, ahead, range).",
    ),
    command_capability(
        "queue.arrive",
        CapabilityExposure.PUBLIC,
        "Record that the client of a remote turn arrived («ya llegué»), keeping its place.",
        revision=RevisionPolicy.REQUIRED,
        party_scope="queue.manage",
        override_capability="queue.subject_override",
        # Reversible in effect (the client can leave); low impact: it only makes the turn
        # callable and marks the appointment's attendance.
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "queue.configure_policy",
        CapabilityExposure.OPERATOR,
        "Replace a queue's turn policy (ordering, remote turns, caps, notice thresholds).",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    # ADR 0030 (the complete arrival-order queue): every one has a risk class, so the
    # assistant can do what the secretary does when the owner hands it on.
    command_capability(
        "queue.configure_sessions",
        CapabilityExposure.OPERATOR,
        "Create, change or deactivate a queue's sessions (tandas: weekdays, start, cap).",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "queue.report_delay",
        CapabilityExposure.OPERATOR,
        "Record that a queue's session of a day starts later (the professional is late).",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "queue.issue_turn",
        CapabilityExposure.OPERATOR,
        "Give a numbered turn to a patient Party for today or a later day (desk, phone).",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    query_capability(
        "queue.read_metrics",
        CapabilityExposure.OPERATOR,
        "Read per-session queue metrics (served, pace, absences, refused requests).",
    ),
    command_capability(
        "queue.call_next",
        CapabilityExposure.OPERATOR,
        "Advance a service queue by calling the deterministic next entry.",
        revision=RevisionPolicy.SERVER_SELECTED,
    ),
    command_capability(
        "queue.check_in",
        CapabilityExposure.OPERATOR,
        "Check in a reservation-backed subject or admit a walk-in to a live queue.",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "queue.configure",
        CapabilityExposure.OPERATOR,
        "Create, close or reopen a service queue and set its waiting-room display settings.",
    ),
    command_capability(
        "queue.manage_intake",
        CapabilityExposure.OPERATOR,
        "Stop or reopen queue intake using optimistic concurrency.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "queue.classify_expected_workload",
        CapabilityExposure.OPERATOR,
        "Assign, correct, or clear expected workload while a QueueEntry is waiting or called.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "queue.mark_no_show",
        CapabilityExposure.OPERATOR,
        "Mark one called QueueEntry as no-show without fabricating service execution.",
        revision=RevisionPolicy.REQUIRED,
    ),
    query_capability(
        "queue.staff_read",
        CapabilityExposure.OPERATOR,
        "Read the active staff live-queue projection.",
    ),
    # Waiting-room screen (2026-11-26): ticket codes, room and counts, never a full name,
    # phone, document, reason or priority kind. Grantable to a display-only integration.
    query_capability(
        "queue.display_read",
        CapabilityExposure.OPERATOR,
        "Read the PII-free waiting-room display projection of one queue (codes, room, counts).",
    ),
    query_capability(
        "queue.staff_history_read",
        CapabilityExposure.OPERATOR,
        "Read bounded terminal queue history for staff operations.",
    ),
    command_capability(
        "queue.subject_override",
        CapabilityExposure.OPERATOR,
        "Permission to operate on queue subjects without delegated Party authority.",
        runtime_available=False,
    ),
    query_capability(
        "workload.list",
        CapabilityExposure.OPERATOR,
        "List active operational workload classifications used by live service.",
    ),
    command_capability(
        "workload.create",
        CapabilityExposure.OPERATOR,
        "Create a tenant operational workload classification with a stable key.",
    ),
    command_capability(
        "workload.update",
        CapabilityExposure.OPERATOR,
        "Rename an active operational workload classification without changing its stable key.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "workload.deactivate",
        CapabilityExposure.OPERATOR,
        "Deactivate an operational workload classification without deleting history.",
        revision=RevisionPolicy.REQUIRED,
    ),
)
