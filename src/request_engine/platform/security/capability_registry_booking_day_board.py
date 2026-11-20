from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    RevisionPolicy,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

BOOKING_DAY_BOARD_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    query_capability(
        "appointments.day_board",
        CapabilityExposure.OPERATOR,
        "Read the bounded operator reservation day board without per-subject authority.",
    ),
    command_capability(
        "appointments.annotate",
        CapabilityExposure.OPERATOR,
        "Add an append-only staff note to an appointment without per-subject authority.",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "appointments.change_subject",
        CapabilityExposure.OPERATOR,
        (
            "Move an appointment to the right patient («esta cita es de otra persona») or "
            "correct whether it is for a patient or a visitador médico, keeping its time, "
            "Resources and service. HUMAN staff only."
        ),
        revision=RevisionPolicy.REQUIRED,
        # Owner request 2026-11-11: reversible (staff can move it back); booked-by
        # provenance and the commitment never change.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "appointments.closure_offers_start",
        CapabilityExposure.OPERATOR,
        (
            "After a closed day or provider block, hold 2-3 alternative times for each "
            "affected appointment (nearest first) and offer them to each patient, paced."
        ),
        # T4 (owner decision 2026-11-10): a mass patient notice; only the owner/admin
        # side and the panel trigger it, never the patient assistant.
        risk_class=OperationRiskClass.EXTERNAL_COMMITMENT,
    ),
    query_capability(
        "appointments.closure_offers_read",
        CapabilityExposure.OPERATOR,
        "Read closure offer progress (sent, answered, moved, pending) and the call list.",
    ),
    command_capability(
        "appointments.closure_offers_manage",
        CapabilityExposure.OPERATOR,
        (
            "Stop a closure offer run or record that staff called a patient of the "
            "call list. HUMAN staff only."
        ),
        revision=RevisionPolicy.REQUIRED,
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
)
