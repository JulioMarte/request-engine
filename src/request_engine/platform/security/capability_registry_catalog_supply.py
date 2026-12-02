from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

CATALOG_SUPPLY_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    query_capability(
        "catalog.read_configuration",
        CapabilityExposure.OPERATOR,
        "Read tenant capability vocabulary and exact-version Offering configuration/revisions.",
    ),
    command_capability(
        "catalog.manage",
        CapabilityExposure.OPERATOR,
        (
            "Manage tenant Catalog configuration, including Locations, service/capability "
            "configuration, Offerings, operational hours, contacts, holidays and booking terms."
        ),
        # REVERSIBLE_WRITE: every change is tenant configuration that a later command can
        # restore. Booking-term prices are configuration of what will be quoted, not money
        # movement (no charge, refund or payout happens here), so this is not FINANCIAL.
        # Writes still require an exact operations.manage_* Representation per command.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
)
