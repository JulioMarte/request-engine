from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    RevisionPolicy,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

# Receivables and payment reminders (migration 0036, policy v18; design cobros §5).
RECEIVABLE_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    # The billing system's integration writes by its own reference (PUT, the body is the
    # whole truth: the same body again changes nothing). Unclassified for AGENT
    # principals on purpose (systems, not assistants, ingest).
    command_capability(
        "receivables.ingest",
        CapabilityExposure.OPERATOR,
        (
            "Create or update a receivable by the billing system's own reference; "
            "resolves the customer only to existing Parties of the business."
        ),
    ),
    query_capability(
        "receivables.read",
        CapabilityExposure.OPERATOR,
        "List and read the business's receivables and its payment reminder policy.",
    ),
    query_capability(
        "receivables.read_own",
        CapabilityExposure.PUBLIC,
        "List the pending receivables of the channel-attested holder.",
    ),
    command_capability(
        "receivables.manage",
        CapabilityExposure.OPERATOR,
        "Mark a receivable paid or cancelled, or record a patient's reminder opt-out.",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.EXTERNAL_COMMITMENT,
    ),
    command_capability(
        "receivables.configure",
        CapabilityExposure.OPERATOR,
        "Configure the business's payment reminders and authorized payment-link domains.",
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
)
