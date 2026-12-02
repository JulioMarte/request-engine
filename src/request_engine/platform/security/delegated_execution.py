"""Risk classes that admit staff floor commands only under a HUMAN delegation.

Some operational commands stay *unclassified* for an AGENT acting on its own standing
authority (the patient-facing assistant must never run the front desk): calling the
next patient, returning a called patient, skipping, marking a no-show, creating a
queue, configuring quiet hours. When the same AGENT executes under a HUMAN staff
member's delegation (``X-RE-Delegation-ID``) it acts for that person, so these
commands receive the risk class below. They are still bounded by the delegation ∩ the
person's current grants, by the agent policy's allowed/denied lists and risk ceiling,
and by the mutation budget. AUTHORITY_CHANGE is never admissible.

This table classifies risk only; it grants no capability.
"""

from collections.abc import Mapping
from types import MappingProxyType

from request_engine.platform.security.capability_types import CapabilityDefinition
from request_engine.platform.security.operation_risk import OperationRiskClass

DELEGATED_STAFF_RISK_CLASSES: Mapping[str, OperationRiskClass] = MappingProxyType(
    {
        # queue_service_queue_create / queue_service_queue_set_active
        "queue.configure": OperationRiskClass.REVERSIBLE_WRITE,
        # queue_call_next: undone by queue_entry_return_to_waiting
        "queue.call_next": OperationRiskClass.REVERSIBLE_WRITE,
        "queue.return_to_waiting": OperationRiskClass.REVERSIBLE_WRITE,
        "queue.skip": OperationRiskClass.REVERSIBLE_WRITE,
        "queue.operator_select": OperationRiskClass.REVERSIBLE_WRITE,
        # terminal for that turn and visible to the patient
        "queue.mark_no_show": OperationRiskClass.EXTERNAL_COMMITMENT,
        # service_session_start: the called patient goes in (the desk says «ya pasó»).
        "service_session.start": OperationRiskClass.REVERSIBLE_WRITE,
        # service_session_complete: terminal for that turn («ya salió, llama al siguiente»);
        # without it a day run from the chat ends with nobody recorded as attended.
        "service_session.complete": OperationRiskClass.EXTERNAL_COMMITMENT,
        # communications_configure_quiet_hours / _channel_policy
        "communications.configure": OperationRiskClass.REVERSIBLE_WRITE,
    }
)


def agent_execution_risk(
    definition: CapabilityDefinition, *, delegated: bool
) -> OperationRiskClass | None:
    """The risk class an AGENT is judged by; None means not agent-executable."""

    risk = definition.effective_risk_class
    if risk is None and delegated:
        return DELEGATED_STAFF_RISK_CLASSES.get(definition.key)
    return risk


__all__ = ["DELEGATED_STAFF_RISK_CLASSES", "agent_execution_risk"]
