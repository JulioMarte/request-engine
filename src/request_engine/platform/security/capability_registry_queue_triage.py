from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    RevisionPolicy,
    command_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

QUEUE_TRIAGE_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    command_capability(
        "queue.operator_select",
        CapabilityExposure.OPERATOR,
        "Call one specific waiting queue entry with a closed audited reason.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "queue.recall_hold",
        CapabilityExposure.OPERATOR,
        "Temporarily gate one waiting queue entry behind a closed recall condition.",
        revision=RevisionPolicy.REQUIRED,
        # F7g: the patient's own «salgo un momento» from WhatsApp (holder authority with
        # X-RE-Inbound-Contact). The entry keeps its place; reversible by release.
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "queue.skip",
        CapabilityExposure.OPERATOR,
        "Defer the current eligible FIFO head for exactly one later selection.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "queue.release_recall_hold",
        CapabilityExposure.OPERATOR,
        "Release one active recall hold and return the entry to its original FIFO position.",
        revision=RevisionPolicy.REQUIRED,
        # F7g: «ya volví» from the patient's own number.
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "queue.place",
        CapabilityExposure.OPERATOR,
        "Place one waiting turn just before another waiting turn of the same day, or last.",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "queue.set_priority",
        CapabilityExposure.OPERATOR,
        "Set the closed priority kind of one waiting turn (urgent, preferential, visitor).",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "queue.return_to_waiting",
        CapabilityExposure.OPERATOR,
        "Return a called turn whose patient is not at the desk to the waiting line.",
        revision=RevisionPolicy.REQUIRED,
    ),
)
