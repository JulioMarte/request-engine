from .http_surface import PUBLIC_HTTP_OPERATIONS as V3_HTTP_OPERATIONS
from .http_surface import PublicHttpOperation
from .http_surface_administrative_configuration import ADMINISTRATIVE_CONFIGURATION_HTTP_OPERATIONS
from .http_surface_agent import AGENT_HTTP_OPERATIONS
from .http_surface_authority_inspection import RESOURCE_AUTHORITY_INSPECTION_HTTP_OPERATIONS
from .http_surface_changes import CHANGES_HTTP_OPERATIONS
from .http_surface_communication_preferences import COMMUNICATION_PREFERENCE_HTTP_OPERATIONS
from .http_surface_controller_policy import CONTROLLER_POLICY_HTTP_OPERATIONS
from .http_surface_day_board import DAY_BOARD_HTTP_OPERATIONS
from .http_surface_delegation import DELEGATION_HTTP_OPERATIONS
from .http_surface_f3 import F3_HTTP_OPERATIONS
from .http_surface_f4 import F4_HTTP_OPERATIONS
from .http_surface_f5 import F5_HTTP_OPERATIONS
from .http_surface_f5_workflow import F5_WORKFLOW_HTTP_OPERATIONS
from .http_surface_f6 import F6_HTTP_OPERATIONS
from .http_surface_f6_tools import F6_TOOL_HTTP_OPERATIONS
from .http_surface_f7 import F7_HTTP_OPERATIONS
from .http_surface_identity_binding import IDENTITY_BINDING_HTTP_OPERATIONS
from .http_surface_identity_link import IDENTITY_LINK_HTTP_OPERATIONS
from .http_surface_integration import INTEGRATION_HTTP_OPERATIONS
from .http_surface_onboarding import ONBOARDING_HTTP_OPERATIONS
from .http_surface_operation_catalog import OPERATION_CATALOG_HTTP_OPERATIONS
from .http_surface_receivables import RECEIVABLE_HTTP_OPERATIONS
from .http_surface_s0b import S0B_HTTP_OPERATIONS
from .http_surface_s0b2 import S0B2_HTTP_OPERATIONS
from .http_surface_s0c import S0C_HTTP_OPERATIONS
from .http_surface_s0d import S0D_HTTP_OPERATIONS
from .http_surface_s5 import S5_HTTP_OPERATIONS
from .http_surface_staff import STAFF_HTTP_OPERATIONS
from .http_surface_third_party import THIRD_PARTY_HTTP_OPERATIONS

PUBLIC_HTTP_OPERATIONS: tuple[PublicHttpOperation, ...] = (
    V3_HTTP_OPERATIONS
    + F3_HTTP_OPERATIONS
    + F4_HTTP_OPERATIONS
    + F5_HTTP_OPERATIONS
    + F5_WORKFLOW_HTTP_OPERATIONS
    + F6_HTTP_OPERATIONS
    + F6_TOOL_HTTP_OPERATIONS
    + F7_HTTP_OPERATIONS
    + S0B_HTTP_OPERATIONS
    + S0B2_HTTP_OPERATIONS
    + S0C_HTTP_OPERATIONS
    + S0D_HTTP_OPERATIONS
    + DAY_BOARD_HTTP_OPERATIONS
    + S5_HTTP_OPERATIONS
    + ONBOARDING_HTTP_OPERATIONS
    + STAFF_HTTP_OPERATIONS
    + AGENT_HTTP_OPERATIONS
    + INTEGRATION_HTTP_OPERATIONS
    + DELEGATION_HTTP_OPERATIONS
    + IDENTITY_BINDING_HTTP_OPERATIONS
    + IDENTITY_LINK_HTTP_OPERATIONS
    + CONTROLLER_POLICY_HTTP_OPERATIONS
    + RESOURCE_AUTHORITY_INSPECTION_HTTP_OPERATIONS
    + OPERATION_CATALOG_HTTP_OPERATIONS
    + ADMINISTRATIVE_CONFIGURATION_HTTP_OPERATIONS
    + CHANGES_HTTP_OPERATIONS
    + THIRD_PARTY_HTTP_OPERATIONS
    + RECEIVABLE_HTTP_OPERATIONS
    + COMMUNICATION_PREFERENCE_HTTP_OPERATIONS
)

MATRIX_OPERATIONS: tuple[PublicHttpOperation, ...] = (
    V3_HTTP_OPERATIONS
    + F7_HTTP_OPERATIONS
    + S0B_HTTP_OPERATIONS
    + S0B2_HTTP_OPERATIONS
    + S0C_HTTP_OPERATIONS
    + DAY_BOARD_HTTP_OPERATIONS
    + S5_HTTP_OPERATIONS
    + ONBOARDING_HTTP_OPERATIONS
    + STAFF_HTTP_OPERATIONS
)


def operation_keys() -> frozenset[tuple[str, str]]:
    return frozenset(operation.operation_key for operation in PUBLIC_HTTP_OPERATIONS)
