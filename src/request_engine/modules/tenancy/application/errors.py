"""Typed errors for tenancy-owned command failures."""

from datetime import datetime
from uuid import UUID


class PartyRegistryError(Exception):
    """Base class for typed party registry command failures."""


class BootstrapAuthorityPartyInvalid(PartyRegistryError):
    """The requested bootstrap authority Party is not a usable tenant organization Party."""

    def __init__(self, party_id: UUID) -> None:
        super().__init__(f"Party {party_id} is not an active organization Party of this tenant")
        self.party_id = party_id


class PartyNotFound(PartyRegistryError):
    def __init__(self, party_id: UUID) -> None:
        super().__init__(f"Party {party_id} was not found")
        self.party_id = party_id


class PartyContactPointNotFound(PartyRegistryError):
    def __init__(
        self,
        party_id: UUID,
        contact_point_id: UUID | None = None,
        *,
        channel: str | None = None,
        normalized_value: str | None = None,
    ) -> None:
        identifier = (
            str(contact_point_id)
            if contact_point_id is not None
            else f"{channel} {normalized_value}"
        )
        super().__init__(f"Contact point {identifier} was not found on Party {party_id}")
        self.party_id = party_id
        self.contact_point_id = contact_point_id
        self.channel = channel
        self.normalized_value = normalized_value


class PartyContactPointExists(PartyRegistryError):
    def __init__(self, party_id: UUID, channel: str, normalized_value: str) -> None:
        super().__init__(
            f"Party {party_id} already has a {channel} contact point {normalized_value}"
        )
        self.party_id = party_id
        self.channel = channel
        self.normalized_value = normalized_value


class PartyDocumentConflict(PartyRegistryError):
    def __init__(
        self,
        reason: str,
        *,
        existing_party_id: UUID | None = None,
        existing_display_name: str | None = None,
        conflict: str | None = None,
    ) -> None:
        super().__init__(f"party identity document conflict: {reason}")
        self.reason = reason
        self.existing_party_id = existing_party_id
        self.existing_display_name = existing_display_name
        # "party_has_other_document" | "value_held_by_other_party" (None: not classified).
        self.conflict = conflict


class PartyRevisionNotFound(PartyRegistryError):
    def __init__(self, party_id: UUID, revision: int) -> None:
        super().__init__(f"Revision {revision} was not found on Party {party_id}")
        self.party_id = party_id
        self.revision = revision


class PartyRevisionTargetInvalid(PartyRegistryError):
    def __init__(self, party_id: UUID, target_revision: int, current_revision: int) -> None:
        super().__init__(
            f"Target revision {target_revision} is ahead of Party {party_id}"
            f" (current revision {current_revision})"
        )
        self.party_id = party_id
        self.target_revision = target_revision
        self.current_revision = current_revision


class PrincipalContactNotFound(PartyRegistryError):
    def __init__(self, principal_id: UUID, contact_id: UUID) -> None:
        super().__init__(
            f"Administrative contact {contact_id} was not found on Principal {principal_id}"
        )
        self.principal_id = principal_id
        self.contact_id = contact_id


class PrincipalContactExists(PartyRegistryError):
    def __init__(self, principal_id: UUID, channel: str, normalized_value: str) -> None:
        super().__init__(
            f"Principal {principal_id} already has an active {channel} contact {normalized_value}"
        )
        self.principal_id = principal_id
        self.channel = channel
        self.normalized_value = normalized_value


class VerificationCodeInvalid(PartyRegistryError):
    def __init__(self, attempts_remaining: int) -> None:
        super().__init__(
            f"verification code does not match ({attempts_remaining} attempts remaining)"
        )
        self.attempts_remaining = attempts_remaining


class VerificationCodeExpired(PartyRegistryError):
    def __init__(self) -> None:
        super().__init__("no pending verification code is valid for this contact")


class VerificationAlreadyPending(PartyRegistryError):
    def __init__(self, expires_at: datetime) -> None:
        super().__init__("an unexpired verification code is already pending for this contact")
        self.expires_at = expires_at


class VerificationAttemptsExhausted(PartyRegistryError):
    def __init__(self) -> None:
        super().__init__("verification attempts are exhausted; request a new code")


class StaffContactForbidden(PartyRegistryError):
    def __init__(self, principal_id: UUID) -> None:
        super().__init__(
            f"Principal {principal_id} is not a human operator and may not manage"
            " staff administrative contacts"
        )
        self.principal_id = principal_id


class StaffMembershipError(Exception):
    """Base class for stable Staff lifecycle failures."""


class StaffMembershipForbidden(StaffMembershipError):
    """The current actor may not perform the requested Staff lifecycle operation."""


class StaffMembershipNotFound(StaffMembershipError):
    """No Staff membership is visible in the current tenant for the supplied identifier."""


class StaffMembershipRevisionConflict(StaffMembershipError):
    """The requested Staff or authority revision is stale."""


class StaffMembershipConflict(StaffMembershipError):
    """The requested Staff lifecycle mutation conflicts with current persisted state."""


class StaffInvitationIdentityAlreadyLinked(StaffMembershipConflict):
    """Invitation acceptance cannot duplicate or revive an existing tenant identity link."""


class StaffInvitationProposalDuplicate(StaffMembershipConflict):
    """A pending proposal or pending invitation already covers this email."""


class StaffInvitationProposalNotPending(StaffMembershipConflict):
    """The proposal was already approved or rejected."""


class StaffMembershipInputInvalid(StaffMembershipError):
    """The requested Staff lifecycle mutation violates an input contract."""


class IdentityBindingLifecycleError(Exception):
    """Base class for stable tenant identity-binding lifecycle failures."""


class IdentityBindingLifecycleForbidden(IdentityBindingLifecycleError):
    """The current actor may not perform the requested identity binding operation."""


class IdentityBindingLifecycleNotFound(IdentityBindingLifecycleError):
    """No identity binding is visible in the current tenant for the supplied identifier."""


class IdentityBindingLifecycleRevisionConflict(IdentityBindingLifecycleError):
    """The requested identity binding revision is stale."""


class IdentityBindingLifecycleConflict(IdentityBindingLifecycleError):
    """The requested identity binding mutation conflicts with current persisted state."""


class IdentityBindingLifecycleInputInvalid(IdentityBindingLifecycleError):
    """The requested identity binding mutation violates an input contract."""


class IdentityLinkError(Exception):
    """Base class for stable self-service identity-link failures."""


class IdentityLinkForbidden(IdentityLinkError):
    """The current actor may not self-link a second identity."""


class IdentityLinkNotFound(IdentityLinkError):
    """No identity-link intent is visible in the current tenant for the supplied identifier."""


class IdentityLinkRevisionConflict(IdentityLinkError):
    """The actor binding revision captured by the intent is stale."""


class IdentityLinkConflict(IdentityLinkError):
    """The identity-link intent or subject conflicts with current persisted state."""


class IdentityLinkInputInvalid(IdentityLinkError):
    """The requested identity-link command violates an input contract."""


class IdentityLinkNotConfigured(IdentityLinkError):
    """The deployment does not compose the proof method required by this intent."""


class AgentGovernanceError(Exception):
    """Base class for stable Agent governance failures."""


class AgentGovernanceForbidden(AgentGovernanceError):
    """The current actor may not perform the requested Agent governance operation."""


class AgentGovernanceNotFound(AgentGovernanceError):
    """No Agent profile is visible in the current tenant for the supplied identifier."""


class AgentGovernanceRevisionConflict(AgentGovernanceError):
    """The requested Agent profile or authority revision is stale."""


class AgentGovernanceConflict(AgentGovernanceError):
    """The requested Agent governance mutation conflicts with current persisted state."""


class AgentGovernanceInputInvalid(AgentGovernanceError):
    """The requested Agent governance mutation violates an input contract."""


class IntegrationGovernanceError(Exception):
    """Base class for stable INTEGRATION governance failures."""


class IntegrationGovernanceForbidden(IntegrationGovernanceError):
    """The current actor may not perform the requested INTEGRATION governance operation."""


class IntegrationGovernanceNotFound(IntegrationGovernanceError):
    """No INTEGRATION Principal is visible in the current tenant for the supplied identifier."""


class IntegrationGovernanceRevisionConflict(IntegrationGovernanceError):
    """The requested INTEGRATION Principal or authority revision is stale."""


class IntegrationGovernanceConflict(IntegrationGovernanceError):
    """The requested INTEGRATION governance mutation conflicts with current persisted state."""


class IntegrationGovernanceInputInvalid(IntegrationGovernanceError):
    """The requested INTEGRATION governance mutation violates an input contract."""


class AgentPolicyError(Exception):
    """Base class for stable Agent policy failures."""


class AgentPolicyForbidden(AgentPolicyError):
    """The current actor may not perform the requested Agent policy operation."""


class AgentPolicyNotFound(AgentPolicyError):
    """No Agent policy is visible in the current tenant for the supplied Agent."""


class AgentPolicyInputInvalid(AgentPolicyError):
    """The requested Agent policy change violates an input contract."""


class DelegationError(Exception):
    """Base class for stable delegation failures."""


class DelegationForbidden(DelegationError):
    """The current actor may not perform the requested delegation operation."""


class DelegationNotFound(DelegationError):
    """No delegation is visible in the current tenant for the supplied identifier."""


class DelegationRevisionConflict(DelegationError):
    """The requested delegation revision is stale."""


class DelegationConflict(DelegationError):
    """The requested delegation mutation conflicts with current persisted state."""


class DelegationInputInvalid(DelegationError):
    """The requested delegation mutation violates an input contract."""


class ControllerPolicyUpgradeError(Exception):
    """Base class for stable tenant controller-policy upgrade failures."""


class ControllerPolicyUpgradeForbidden(ControllerPolicyUpgradeError):
    """The current actor may not perform the requested controller-policy upgrade."""


class ControllerPolicyUpgradeNotFound(ControllerPolicyUpgradeError):
    """No upgradeable Principal is visible in the current tenant for the identifier."""


class ControllerPolicyUpgradeRevisionConflict(ControllerPolicyUpgradeError):
    """The requested Principal authority revision is stale."""


class ControllerPolicyUpgradeConflict(ControllerPolicyUpgradeError):
    """The requested upgrade conflicts with persisted authority state."""


class ControllerPolicyUpgradeInputInvalid(ControllerPolicyUpgradeError):
    """The requested upgrade violates an input contract or names an unknown policy."""


class PartyAuthorityStaffOnly(PartyRegistryError):
    """Third-party authority facts are recorded only by a human staff operator."""

    def __init__(self, principal_id: UUID) -> None:
        super().__init__(
            f"Principal {principal_id} is not a human operator and may not record"
            " third-party authority facts"
        )
        self.principal_id = principal_id


class PartyAuthorityInputInvalid(PartyRegistryError):
    """A third-party authority command violates an input or linkage rule."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PartyContactPointPossessionVerified(PartyRegistryError):
    """A possession-verified contact point cannot be reassigned to another Party."""

    def __init__(self, party_id: UUID, contact_point_id: UUID) -> None:
        super().__init__(
            f"Contact point {contact_point_id} of Party {party_id} is possession-verified;"
            " withdraw possession before marking it as another Party's number"
        )
        self.party_id = party_id
        self.contact_point_id = contact_point_id


class PartyContactPointBelongsToOtherParty(PartyRegistryError):
    """Possession can only be verified on a contact point that is the Party's own."""

    def __init__(self, party_id: UUID, contact_point_id: UUID) -> None:
        super().__init__(
            f"Contact point {contact_point_id} of Party {party_id} belongs to another Party"
        )
        self.party_id = party_id
        self.contact_point_id = contact_point_id


class PartyContactPossessionConflict(PartyRegistryError):
    """Another Party already holds this channel value as its own verified number."""

    def __init__(self, party_id: UUID, contact_point_id: UUID) -> None:
        super().__init__(
            "another Party already holds this contact value as its own possession-verified"
            " contact point"
        )
        self.party_id = party_id
        self.contact_point_id = contact_point_id


class PartyRelationshipNotFound(PartyRegistryError):
    def __init__(self, party_id: UUID, relationship_id: UUID) -> None:
        super().__init__(f"Relationship {relationship_id} was not found on Party {party_id}")
        self.party_id = party_id
        self.relationship_id = relationship_id


class PartyRelationshipExists(PartyRegistryError):
    def __init__(self, party_id: UUID, related_party_id: UUID, kind: str) -> None:
        super().__init__(
            f"Party {party_id} already has an active {kind} relationship with"
            f" Party {related_party_id}"
        )
        self.party_id = party_id
        self.related_party_id = related_party_id
        self.kind = kind


class PartyRepresentationNotFound(PartyRegistryError):
    def __init__(self, party_id: UUID, representation_id: UUID) -> None:
        super().__init__(f"Representation {representation_id} was not found on Party {party_id}")
        self.party_id = party_id
        self.representation_id = representation_id


class PartyRepresentationExists(PartyRegistryError):
    def __init__(self, represented_party_id: UUID, representative_party_id: UUID) -> None:
        super().__init__(
            f"Party {representative_party_id} already holds an active Representation of"
            f" Party {represented_party_id} for a requested scope"
        )
        self.represented_party_id = represented_party_id
        self.representative_party_id = representative_party_id


class HolderContactRequired(PartyRegistryError):
    """Only the holder, attested from their own verified number, may authorize or revoke."""

    def __init__(self) -> None:
        super().__init__(
            "the sender does not currently hold a verified number of their own in this business"
        )


class RepresentativeAmbiguous(PartyRegistryError):
    """Several people list the representative's number and none holds it as their own."""

    def __init__(self) -> None:
        super().__init__(
            "the representative's number is shared by several people; staff must decide who"
        )
