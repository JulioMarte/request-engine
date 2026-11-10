"""Routine staff authority cannot silently go missing again (owner decision 2026-11-10).

Protected risk: a tenant capability with a current owner operation is added to the
registry but never to the owner's default authority, so nobody in a business can
hold it or delegate it to staff or the assistant (the ``parties.rename`` gap); or a
command stays unclassified for agents, so the assistant can never execute it even
when the owner grants it. Both used to fail silently.

Oracle: ``tests/fixtures/owner_authority_oracle.py`` (hand-reviewed; the DB proof in
``tests/db/test_initial_controller_policy.py`` pins the immutable manifest to it).
The registry is enumerated in full, so the panel's and the assistant's lists (which
live in other repositories) are covered as subsets.
"""

from owner_authority_oracle import (
    AGENT_UNCLASSIFIED_COMMANDS,
    CURRENT_OWNER_AUTHORITY,
    OWNER_AUTHORITY_EXCLUSIONS,
)

from request_engine.platform.security.capabilities import CAPABILITIES, CAPABILITY_BY_KEY
from request_engine.platform.security.capability_types import (
    AuthorityPlane,
    CapabilityDefinition,
    CapabilityExposure,
    CapabilityKind,
)

_FIX = (
    "Decide explicitly: add it to a new tenant-controller policy version (migration + "
    "tests/fixtures/owner_authority_oracle.py + docs/architecture/initial-controller-policy.md) "
    "or list it with a reason in the oracle's exclusions."
)


def _tenant_runtime(definition: CapabilityDefinition) -> bool:
    return (
        definition.exposure in {CapabilityExposure.PUBLIC, CapabilityExposure.OPERATOR}
        and definition.authority_plane is not AuthorityPlane.PLATFORM
        and definition.runtime_available
    )


def test_every_tenant_capability_is_owner_authority_or_a_documented_exclusion() -> None:
    missing = sorted(
        d.key
        for d in CAPABILITIES
        if _tenant_runtime(d)
        and d.key not in CURRENT_OWNER_AUTHORITY
        and d.key not in OWNER_AUTHORITY_EXCLUSIONS
    )
    assert not missing, f"no business owner can hold or delegate {missing}. {_FIX}"


def test_owner_authority_and_exclusions_are_coherent() -> None:
    unknown = sorted(
        key
        for key in (*CURRENT_OWNER_AUTHORITY, *OWNER_AUTHORITY_EXCLUSIONS)
        if key not in CAPABILITY_BY_KEY
    )
    assert not unknown, f"oracle names unregistered capabilities: {unknown}"
    both = sorted(set(OWNER_AUTHORITY_EXCLUSIONS) & CURRENT_OWNER_AUTHORITY)
    assert not both, f"excluded capabilities are also owner authority: {both}"
    platform = sorted(
        key
        for key in CURRENT_OWNER_AUTHORITY
        if CAPABILITY_BY_KEY[key].authority_plane is AuthorityPlane.PLATFORM
    )
    assert not platform, f"tenant owner authority must never include platform plane: {platform}"
    assert all(reason.strip() for reason in OWNER_AUTHORITY_EXCLUSIONS.values())


def test_every_tenant_command_is_agent_classified_or_a_documented_exclusion() -> None:
    unclassified = sorted(
        d.key
        for d in CAPABILITIES
        if _tenant_runtime(d)
        and d.kind is CapabilityKind.COMMAND
        and d.effective_risk_class is None
        and d.key not in AGENT_UNCLASSIFIED_COMMANDS
    )
    assert not unclassified, (
        f"the assistant can never execute {unclassified} even when the owner grants "
        "them (agent_policy_http denies unclassified operations). Give each an honest "
        "risk_class in the capability registry or list it with a reason in "
        "AGENT_UNCLASSIFIED_COMMANDS."
    )


def test_agent_exclusions_are_not_stale() -> None:
    stale = sorted(
        key
        for key in AGENT_UNCLASSIFIED_COMMANDS
        if key not in CAPABILITY_BY_KEY
        or CAPABILITY_BY_KEY[key].effective_risk_class is not None
        or CAPABILITY_BY_KEY[key].kind is not CapabilityKind.COMMAND
    )
    assert not stale, f"remove classified/unknown entries from AGENT_UNCLASSIFIED_COMMANDS: {stale}"
    assert all(reason.strip() for reason in AGENT_UNCLASSIFIED_COMMANDS.values())


def test_front_desk_party_corrections_are_owner_authority_and_agent_executable() -> None:
    # The concrete regression: correcting a person's name and its undo.
    for key in (
        "parties.rename",
        "parties.rollback_identity",
        "parties.read_revisions",
        "parties.add_contact_point",
        "parties.deactivate_contact_point",
        "parties.add_document",
    ):
        assert key in CURRENT_OWNER_AUTHORITY, key
        assert CAPABILITY_BY_KEY[key].effective_risk_class is not None, key
