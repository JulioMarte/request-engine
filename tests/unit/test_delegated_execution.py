"""The delegated-only risk table stays a narrow, honest exception (INV-STAFF-DELEGATION-001).

Catches: an entry that silently re-classifies an already classified capability (the
table must only admit unclassified staff commands), a non-operational or unknown key,
an authority_change class, and the table leaking into standing (undelegated) mode.
"""

from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.capability_types import AuthorityPlane, CapabilityKind
from request_engine.platform.security.delegated_execution import (
    DELEGATED_STAFF_RISK_CLASSES,
    agent_execution_risk,
)
from request_engine.platform.security.operation_risk import OperationRiskClass


def test_delegated_risk_table_only_admits_unclassified_operational_commands() -> None:
    assert DELEGATED_STAFF_RISK_CLASSES
    for key, risk in DELEGATED_STAFF_RISK_CLASSES.items():
        definition = capability_definition(key)
        assert definition is not None, key
        assert definition.kind is CapabilityKind.COMMAND, key
        assert definition.authority_plane is AuthorityPlane.OPERATIONAL, key
        assert definition.effective_risk_class is None, key
        assert risk is not OperationRiskClass.AUTHORITY_CHANGE, key


def test_delegated_risk_applies_only_under_a_delegation() -> None:
    call_next = capability_definition("queue.call_next")
    assert call_next is not None
    assert agent_execution_risk(call_next, delegated=False) is None
    assert agent_execution_risk(call_next, delegated=True) is OperationRiskClass.REVERSIBLE_WRITE
    # An unclassified command outside the table stays inadmissible even when delegated.
    pause = capability_definition("service_session.pause")
    assert pause is not None
    assert agent_execution_risk(pause, delegated=True) is None
    # Classified capabilities keep their own class in both modes.
    book = capability_definition("appointments.book")
    assert book is not None
    assert agent_execution_risk(book, delegated=True) is book.effective_risk_class
