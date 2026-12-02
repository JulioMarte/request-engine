from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, status
from pydantic import BaseModel, ConfigDict, Field

from request_engine.modules.tenancy.api.party_registry_dependencies import IdempotencyKey
from request_engine.modules.tenancy.application.commands.staff_membership import (
    InviteNativeStaffCommand,
    ReplaceStaffAuthorityCommand,
    StaffMembershipCommands,
    StaffMembershipTargetStatus,
    TransitionStaffMembershipCommand,
    UpdateStaffProfileCommand,
)
from request_engine.modules.tenancy.application.errors import (
    StaffMembershipForbidden,
    StaffMembershipInputInvalid,
)
from request_engine.modules.tenancy.application.staff_authority import MAX_STAFF_CAPABILITIES
from request_engine.platform.http.capability_routes import add_capability_route
from request_engine.platform.security.action_proof import ACTION_PROOF_HEADER, parse_action_proof
from request_engine.platform.security.context import ActorContext, PrincipalKind
from request_engine.platform.security.freshness import enforce_step_up
from request_engine.platform.security.http import require_capability


class NativeStaffInviteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity_authority_id: UUID
    native_identity_id: UUID
    provenance_reference: str = Field(min_length=1, max_length=500)


class NativeStaffInviteView(BaseModel):
    membership_id: UUID
    principal_id: UUID
    binding_id: UUID
    status: str = "invited"


class StaffAuthorityReplaceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_authority_revision: int = Field(ge=1)
    desired_capabilities: list[str] = Field(max_length=MAX_STAFF_CAPABILITIES)
    provenance_reference: str = Field(min_length=1, max_length=500)


class StaffAuthorityReplaceView(BaseModel):
    authority_revision: int


class StaffMembershipTransitionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    target_status: StaffMembershipTargetStatus
    provenance_reference: str = Field(min_length=1, max_length=500)


class StaffMembershipTransitionView(BaseModel):
    membership_revision: int


class StaffProfileUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(min_length=1, max_length=200)
    expected_profile_revision: int = Field(ge=0)
    provenance_reference: str = Field(min_length=1, max_length=500)


class StaffProfileUpdateView(BaseModel):
    profile_revision: int


def add_staff_membership_routes(
    router: APIRouter,
    *,
    commands: StaffMembershipCommands,
    authenticated_actor: Callable[[Request], Awaitable[ActorContext]],
) -> None:
    def authorize(actor: ActorContext, capability: str, *, step_up: bool = True) -> None:
        require_capability(actor, capability)
        if actor.principal_kind is not PrincipalKind.HUMAN:
            raise StaffMembershipForbidden("staff lifecycle commands require a HUMAN actor")
        # ADR 0023: staff authority needs a <= 5 min proof. A presented action proof
        # replaces it and is verified inside the command transaction.
        if step_up:
            enforce_step_up(actor, capability, now=datetime.now(UTC))

    async def update_profile(
        membership_id: UUID,
        body: StaffProfileUpdateBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> StaffProfileUpdateView:
        authorize(actor, "staff.manage_membership")
        try:
            revision = await commands.update_staff_profile(
                actor,
                UpdateStaffProfileCommand(
                    membership_id=membership_id,
                    display_name=body.display_name,
                    expected_profile_revision=body.expected_profile_revision,
                    provenance_reference=body.provenance_reference,
                    idempotency_key=idempotency_key,
                ),
            )
        except ValueError as exc:
            raise StaffMembershipInputInvalid(str(exc)) from None
        return StaffProfileUpdateView(profile_revision=revision)

    add_capability_route(
        router,
        "/members/{membership_id}/profile",
        update_profile,
        methods=["PATCH"],
        capability="staff.manage_membership",
        operation_id="staff_profile_update",
        response_model=StaffProfileUpdateView,
    )

    async def invite_native_staff(
        body: NativeStaffInviteBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> NativeStaffInviteView:
        authorize(actor, "staff.invite")
        try:
            result = await commands.invite_native_staff(
                actor,
                InviteNativeStaffCommand(
                    identity_authority_id=body.identity_authority_id,
                    native_identity_id=body.native_identity_id,
                    provenance_reference=body.provenance_reference,
                    idempotency_key=idempotency_key,
                ),
            )
        except ValueError as exc:
            raise StaffMembershipInputInvalid(str(exc)) from None
        return NativeStaffInviteView(
            membership_id=result.membership_id,
            principal_id=result.principal_id,
            binding_id=result.binding_id,
        )

    async def replace_authority(
        membership_id: UUID,
        body: StaffAuthorityReplaceBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
        action_proof: Annotated[
            str | None,
            Header(
                alias=ACTION_PROOF_HEADER,
                description="Optional single-use passkey approval of exactly this change "
                "(POST /auth/native/sessions/current/webauthn/action-proofs).",
            ),
        ] = None,
    ) -> StaffAuthorityReplaceView:
        proof = parse_action_proof(action_proof)
        authorize(actor, "staff.manage_authority", step_up=proof is None)
        try:
            revision = await commands.replace_staff_authority(
                actor,
                ReplaceStaffAuthorityCommand(
                    membership_id=membership_id,
                    expected_authority_revision=body.expected_authority_revision,
                    desired_capabilities=tuple(body.desired_capabilities),
                    provenance_reference=body.provenance_reference,
                    idempotency_key=idempotency_key,
                    action_proof=proof,
                ),
            )
        except ValueError as exc:
            raise StaffMembershipInputInvalid(str(exc)) from None
        return StaffAuthorityReplaceView(authority_revision=revision)

    async def transition_membership(
        membership_id: UUID,
        body: StaffMembershipTransitionBody,
        actor: Annotated[ActorContext, Depends(authenticated_actor)],
        idempotency_key: IdempotencyKey,
    ) -> StaffMembershipTransitionView:
        authorize(actor, "staff.manage_membership")
        try:
            revision = await commands.transition_staff_membership(
                actor,
                TransitionStaffMembershipCommand(
                    membership_id=membership_id,
                    expected_revision=body.expected_revision,
                    target_status=body.target_status,
                    provenance_reference=body.provenance_reference,
                    idempotency_key=idempotency_key,
                ),
            )
        except ValueError as exc:
            raise StaffMembershipInputInvalid(str(exc)) from None
        return StaffMembershipTransitionView(membership_revision=revision)

    add_capability_route(
        router,
        "/members/native",
        invite_native_staff,
        capability="staff.invite",
        methods=["POST"],
        operation_id="staff_invite",
        response_model=NativeStaffInviteView,
        status_code=status.HTTP_201_CREATED,
    )
    add_capability_route(
        router,
        "/members/{membership_id}/authority",
        replace_authority,
        capability="staff.manage_authority",
        methods=["PUT"],
        operation_id="staff_manage_authority",
        response_model=StaffAuthorityReplaceView,
        summary="Replace a staff member's bounded authority",
        description="HUMAN only, recent authentication (<= 5 min) or an X-RE-Action-Proof "
        "approving exactly this membership, revision and capability set (ADR 0023). "
        "Stale session without proof: 403 reauthentication_required. Proof for another "
        "action: 403 action_proof_mismatch; unknown, used, expired or foreign proof: "
        "403 action_proof_invalid.",
    )
    add_capability_route(
        router,
        "/members/{membership_id}/status",
        transition_membership,
        capability="staff.manage_membership",
        methods=["PUT"],
        operation_id="staff_manage_membership",
        response_model=StaffMembershipTransitionView,
    )
