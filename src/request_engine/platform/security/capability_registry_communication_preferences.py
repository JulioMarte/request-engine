from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

# A person's notification preferences and consent (migration 0041, policy v19; design
# notificaciones genericas N2). The patient assistant holds only the two *_own grants
# (with X-RE-Inbound-Contact); staff operations reach it only through a delegation.
COMMUNICATION_PREFERENCE_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    query_capability(
        "communications.preferences_read_own",
        CapabilityExposure.PUBLIC,
        "Read the notification preferences of the channel-attested holder.",
    ),
    command_capability(
        "communications.preferences_set_own",
        CapabilityExposure.PUBLIC,
        "Record the channel-attested holder's own opt-in or opt-out of a notice category.",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "communications.preferences_read",
        CapabilityExposure.OPERATOR,
        "Read a client's notification preferences and consent records.",
    ),
    command_capability(
        "communications.preferences_manage",
        CapabilityExposure.OPERATOR,
        "Record a client's opt-in or opt-out of a notice category (staff, import).",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
)
