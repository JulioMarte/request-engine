from request_engine.platform.security.capability_types import (
    CapabilityDefinition,
    CapabilityExposure,
    command_capability,
    query_capability,
)
from request_engine.platform.security.operation_risk import OperationRiskClass

PARTY_REGISTRY_CAPABILITIES: tuple[CapabilityDefinition, ...] = (
    command_capability(
        "organization.bootstrap",
        CapabilityExposure.OPERATOR,
        (
            "Establish the initial principal's delegated operational authority "
            "over the tenant business Party."
        ),
        # It issues Representations: authority over authority. Never agent-executable.
        risk_class=OperationRiskClass.AUTHORITY_CHANGE,
    ),
    command_capability(
        "organization.manage_profile",
        CapabilityExposure.OPERATOR,
        "Manage the tenant Organization's operational profile and public contact information.",
        # Revisable profile/contact configuration; still requires operations.manage_profile.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.register",
        CapabilityExposure.PUBLIC,
        "Register a person with contact points and identity documents.",
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "parties.add_contact_point",
        CapabilityExposure.PUBLIC,
        "Add a contact point to an existing person Party.",
        # Front-desk correction (owner decision 2026-11-10); grants no possession or
        # authority by itself and is undone by parties.rollback_identity.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.confirm_contact_point",
        CapabilityExposure.PUBLIC,
        "Confirm an unverified Party contact point as verified.",
    ),
    command_capability(
        "parties.add_administrative_identifier",
        CapabilityExposure.PUBLIC,
        "Add a tenant-owned third-party administrative identifier to a Party.",
        # Owner decision 2026-11-24: the assistant records the patient's insurance
        # (aseguradora + afiliado) typed or photographed in chat, like staff do. Additive
        # and never overwriting (another value conflicts); there is no undo operation yet,
        # so it takes add_document's class rather than a lower one: one ceiling governs both
        # identity-data writes.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.rename",
        CapabilityExposure.PUBLIC,
        "Correct the display name of a person Party.",
        # Owner decision 2026-11-10: the assistant works like staff, so it may correct a
        # client's name too; reversible (parties.rollback_identity) and audited.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.add_document",
        CapabilityExposure.PUBLIC,
        "Add an identity document to an existing person Party.",
        # Same normalization/uniqueness as parties.register (low_impact_write); the
        # document set is restored by parties.rollback_identity.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.deactivate_contact_point",
        CapabilityExposure.PUBLIC,
        "Deactivate one Party contact point; verification is untouched.",
        # Contact-point active states are restored by parties.rollback_identity.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.deactivate",
        CapabilityExposure.PUBLIC,
        "Deactivate a person Party so lookups no longer return it.",
    ),
    command_capability(
        "parties.rollback_identity",
        CapabilityExposure.PUBLIC,
        "Restore a person Party's identity from a prior recorded revision.",
        # The undo of a correction, available to whoever may correct (staff or assistant).
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "identity_exchange.publish",
        CapabilityExposure.OPERATOR,
        "Publish a consented portable identity snapshot for an operator-witnessed Party.",
    ),
    command_capability(
        "identity_exchange.match",
        CapabilityExposure.OPERATOR,
        "Resolve an operator-witnessed cédula to an opaque portable identity candidate.",
    ),
    command_capability(
        "identity_exchange.adopt",
        CapabilityExposure.OPERATOR,
        "Adopt a consented portable identity into a new tenant-owned Party.",
    ),
    query_capability(
        "identity_exchange.subject_lookup",
        CapabilityExposure.PUBLIC,
        (
            "Tell a trusted channel adapter whether the attested sender's own platform "
            "profile can be offered here or saved (two booleans; reveals no clinic)."
        ),
    ),
    command_capability(
        "identity_exchange.subject_consent",
        CapabilityExposure.PUBLIC,
        (
            "Record the attested sender's own consent from their number to save, reuse in "
            "this business, or revoke their platform profile (name and number only)."
        ),
        # T2 (owner decision 2026-11-10): the patient's «sí» moves only identity and contact;
        # reuse creates a normal local Party, revocation stops future reuse.
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "parties.issue_intake_link",
        CapabilityExposure.PUBLIC,
        (
            "Issue a one-time, expiring link to a platform form where the attested sender "
            "gives their cédula and insurance for this business (never in chat)."
        ),
        # T3 (2026-11-10): WhatsApp policy forbids collecting full ID numbers in chat.
        risk_class=OperationRiskClass.LOW_IMPACT_WRITE,
    ),
    command_capability(
        "parties.classify_contact_point",
        CapabilityExposure.OPERATOR,
        "Set a contact point's role and whether the number belongs to another Party.",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.verify_contact_possession",
        CapabilityExposure.OPERATOR,
        (
            "Record or withdraw staff-attested proof that a Party holds one of its own "
            "contact points; possession makes the contact point appointment authority."
        ),
        risk_class=OperationRiskClass.AUTHORITY_CHANGE,
    ),
    command_capability(
        "parties.manage_relationships",
        CapabilityExposure.OPERATOR,
        "Record or revoke an informative Party-to-Party relationship; it grants nothing.",
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    command_capability(
        "parties.manage_representations",
        CapabilityExposure.OPERATOR,
        (
            "Grant or revoke an exact-scope, expiring client-to-client Representation "
            "recorded by staff."
        ),
        risk_class=OperationRiskClass.AUTHORITY_CHANGE,
    ),
    command_capability(
        "parties.authorize_representative",
        CapabilityExposure.PUBLIC,
        (
            "Let the holder, attested from their own verified number, authorize another "
            "person to book or manage their appointments (at most 90 days) or revoke it."
        ),
        # Owner decision 2026-11-10: the holder's own authority, delegated from the
        # holder's number with an explicit yes; expiring and revocable by the holder.
        risk_class=OperationRiskClass.REVERSIBLE_WRITE,
    ),
    query_capability(
        "parties.read_own_representations",
        CapabilityExposure.PUBLIC,
        "Read whom the attested sender authorized, or is authorized by, for appointments.",
    ),
    query_capability(
        "parties.read_relationships",
        CapabilityExposure.PUBLIC,
        "Read a Party's relationships and client-to-client Representations.",
    ),
    command_capability(
        "channels.attest_inbound_contact",
        CapabilityExposure.OPERATOR,
        (
            "Permission for a trusted channel adapter to attest the contact point an "
            "inbound message came from (X-RE-Inbound-Contact)."
        ),
        runtime_available=False,
    ),
    query_capability(
        "parties.lookup",
        CapabilityExposure.PUBLIC,
        "Look up Parties by phone, identity document or display-name prefix.",
    ),
    query_capability(
        "parties.lookup_administrative_identifier",
        CapabilityExposure.PUBLIC,
        "Read and resolve tenant-owned Party administrative identifiers.",
    ),
    query_capability(
        "parties.read_revisions",
        CapabilityExposure.PUBLIC,
        "Read the append-only identity revision ledger of a person Party.",
    ),
)
