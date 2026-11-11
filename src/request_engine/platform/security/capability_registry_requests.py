from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    RevisionPolicy,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

REQUEST_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    command_capability(
        "requests.create_definition",
        CapabilityExposure.OPERATOR,
        "Create a tenant RequestDefinition and initial immutable input/result contract.",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "requests.publish_definition_version",
        CapabilityExposure.OPERATOR,
        "Append an immutable definition version with current definition revision.",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "requests.set_definition_active",
        CapabilityExposure.OPERATOR,
        "Activate or deactivate new intake without deleting historical definitions.",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "requests.read_definitions",
        CapabilityExposure.PUBLIC,
        "Discover typed versioned Request input/result contracts and current revision.",
    ),
    query_capability(
        "requests.read_inbox",
        CapabilityExposure.OPERATOR,
        "Read bounded tenant processing inbox metadata without requester impersonation.",
    ),
    command_capability(
        "requests.submit",
        CapabilityExposure.PUBLIC,
        "Submit durable business demand.",
        party_scope="requests.submit",
        override_capability="requests.party_override",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "requests.read",
        CapabilityExposure.PUBLIC,
        "Read a Request for its authorized requester Party.",
        party_scope="requests.manage",
        override_capability="requests.party_override",
    ),
    command_capability(
        "requests.cancel",
        CapabilityExposure.PUBLIC,
        "Cancel a Request for its authorized requester Party.",
        revision=RevisionPolicy.REQUIRED,
        party_scope="requests.manage",
        override_capability="requests.party_override",
        # The requester's withdrawal of its own submission (requests.submit is
        # reversible_write); same class as appointments.cancel / waitlist.leave.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "requests.record_result",
        CapabilityExposure.INTERNAL,
        "Record a validated result while processing a Request.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "requests.complete",
        CapabilityExposure.INTERNAL,
        "Complete Request processing.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "requests.fail",
        CapabilityExposure.INTERNAL,
        "Fail Request processing with a classified error.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "requests.request_third_party_consent",
        CapabilityExposure.PUBLIC,
        (
            "Record an appointment change a third party asked for and ask the holder "
            "to consent from the holder's verified contact point; nothing changes yet."
        ),
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "requests.respond_third_party_consent",
        CapabilityExposure.PUBLIC,
        (
            "Record the holder's answer, attested from the holder's own verified "
            "contact point; a yes executes the change with the holder's authority."
        ),
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "requests.read_third_party_consent",
        CapabilityExposure.PUBLIC,
        "Read the status and outcome of a third-party consent request.",
    ),
    query_capability(
        "requests.list_unanswered_third_party_consent",
        CapabilityExposure.OPERATOR,
        (
            "List third-party requests the holder never answered (expired), with who "
            "asked and the appointment, for staff follow-up. HUMAN staff only."
        ),
    ),
    command_capability(
        "requests.review_third_party_consent",
        CapabilityExposure.OPERATOR,
        "Record that staff followed up an unanswered third-party request. HUMAN staff only.",
        revision=RevisionPolicy.REQUIRED,
    ),
    command_capability(
        "requests.party_override",
        CapabilityExposure.OPERATOR,
        "Permission to operate on Requests without requester Party authority.",
        runtime_available=False,
    ),
)
