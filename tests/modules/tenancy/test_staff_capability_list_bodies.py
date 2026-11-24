"""Staff capability lists hold up to 512 keys at every HTTP door (was 128).

Plausible defects caught: one Staff body still capped at 128 (the app's «Administrador» role is
135 capabilities, so plan/replace/invite answered 422 and nobody could be made administrator),
the cap removed entirely (an unbounded list), the shared constant drifting from the contract,
or Agent/Integration lists widened by accident together with Staff.
"""

from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from test_staff_membership_admin_router import staff_actor, staff_reads_app

from request_engine.modules.tenancy.api.agent_governance_models import AgentAuthorityReplaceBody
from request_engine.modules.tenancy.api.agent_policy_models import AgentPolicyReplaceBody
from request_engine.modules.tenancy.api.integration_governance_models import (
    IntegrationAuthorityReplaceBody,
)
from request_engine.modules.tenancy.api.staff_action_proofs import (
    StaffInviteActionBody,
    StaffManageAuthorityActionBody,
)
from request_engine.modules.tenancy.api.staff_invitation_proposals import (
    StaffInvitationProposalCreateBody,
)
from request_engine.modules.tenancy.api.staff_invitations import StaffInvitationCreateBody
from request_engine.modules.tenancy.api.staff_membership_reads import StaffAuthorityPlanBody
from request_engine.modules.tenancy.api.staff_membership_routes import StaffAuthorityReplaceBody
from request_engine.modules.tenancy.application.staff_action_proofs import (
    normalize_intended_capabilities,
)
from request_engine.modules.tenancy.application.staff_authority import validate_staff_capabilities
from request_engine.platform.security.capabilities import CAPABILITIES
from request_engine.platform.security.capability_types import AuthorityPlane

# The app's «Administrador» template produced exactly this many keys on 2026-11-24.
_ADMINISTRATOR_SIZE = 135
_STAFF_CEILING = 512
_WORKLOAD_CEILING = 128

_STAFF_VOCABULARY = sorted(
    d.key
    for d in CAPABILITIES
    if d.authority_plane in {AuthorityPlane.TENANT_CONTROL, AuthorityPlane.OPERATIONAL}
)


def _max_items(model: type[BaseModel], field: str) -> int:
    return int(model.model_json_schema()["properties"][field]["maxItems"])


def test_every_staff_capability_list_in_the_contract_allows_512() -> None:
    staff_fields = [
        (StaffAuthorityPlanBody, "desired_capabilities"),
        (StaffAuthorityReplaceBody, "desired_capabilities"),
        (StaffManageAuthorityActionBody, "desired_capabilities"),
        (StaffInviteActionBody, "intended_capabilities"),
        (StaffInvitationCreateBody, "intended_capabilities"),
        (StaffInvitationProposalCreateBody, "intended_capabilities"),
    ]
    assert {(m.__name__, f): _max_items(m, f) for m, f in staff_fields} == {
        (m.__name__, f): _STAFF_CEILING for m, f in staff_fields
    }


def test_agent_and_integration_lists_keep_their_own_128_ceiling() -> None:
    workload_fields = [
        (AgentAuthorityReplaceBody, "desired_capabilities"),
        (AgentPolicyReplaceBody, "allowed_capabilities"),
        (AgentPolicyReplaceBody, "denied_capabilities"),
        (IntegrationAuthorityReplaceBody, "desired_capabilities"),
    ]
    assert {(m.__name__, f): _max_items(m, f) for m, f in workload_fields} == {
        (m.__name__, f): _WORKLOAD_CEILING for m, f in workload_fields
    }


def test_application_validation_accepts_an_administrator_sized_role_and_refuses_513() -> None:
    assert len(_STAFF_VOCABULARY) >= _ADMINISTRATOR_SIZE
    role = _STAFF_VOCABULARY[:_ADMINISTRATOR_SIZE]
    assert validate_staff_capabilities(tuple(reversed(role))) == tuple(role)
    assert normalize_intended_capabilities(role) == tuple(role)

    oversized = tuple(f"x.capability_{index:03d}" for index in range(_STAFF_CEILING + 1))
    for check in (validate_staff_capabilities, normalize_intended_capabilities):
        with pytest.raises(ValueError, match="at most 512"):
            check(oversized)


@pytest.mark.asyncio
async def test_authority_plan_takes_135_capabilities_and_refuses_513_before_the_reader() -> None:
    role = _STAFF_VOCABULARY[:_ADMINISTRATOR_SIZE]
    app, reader = staff_reads_app(staff_actor("staff.manage_authority"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        accepted = await http.post(
            f"/v1/staff/members/{uuid4()}/authority:plan",
            json={"expected_authority_revision": 3, "desired_capabilities": role},
        )
        refused = await http.post(
            f"/v1/staff/members/{uuid4()}/authority:plan",
            json={
                "expected_authority_revision": 3,
                "desired_capabilities": [f"x.c{i}" for i in range(_STAFF_CEILING + 1)],
            },
        )

    assert accepted.status_code == 200, accepted.text
    assert len(accepted.json()["desired"]) == _ADMINISTRATOR_SIZE
    assert refused.status_code == 422, refused.text
    assert len(reader.plan_queries) == 1
    assert reader.plan_queries[0].desired_capabilities == tuple(role)
