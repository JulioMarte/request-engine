from request_engine.platform.security.capabilities import capability_definition
from request_engine.platform.security.capability_types import AuthorityPlane

# Ceiling on one Staff capability list (authority plan/replace, action proofs, invitations and
# proposals). The tenant_control + operational vocabulary has 172 keys today and the app's
# «Administrador» role alone needs 135, so 128 blocked real roles; 512 keeps ~3x headroom while
# still bounding request size. PostgreSQL mirrors it in the invitation/proposal CHECKs
# (migration 0058_staff_capability_ceiling).
MAX_STAFF_CAPABILITIES = 512


def validate_staff_capabilities(capabilities: tuple[str, ...]) -> tuple[str, ...]:
    """Validate the canonical authority vocabulary accepted by Staff commands/plans."""

    if len(capabilities) > MAX_STAFF_CAPABILITIES:
        raise ValueError(f"at most {MAX_STAFF_CAPABILITIES} capabilities")
    if len(set(capabilities)) != len(capabilities):
        raise ValueError("desired_capabilities must not contain duplicates")
    for capability in capabilities:
        definition = capability_definition(capability)
        if definition is None or definition.key != capability:
            raise ValueError(f"unknown or non-canonical capability: {capability}")
        if definition.authority_plane not in {
            AuthorityPlane.TENANT_CONTROL,
            AuthorityPlane.OPERATIONAL,
        }:
            raise ValueError(f"capability is not tenant authority: {capability}")
    return tuple(sorted(capabilities))
