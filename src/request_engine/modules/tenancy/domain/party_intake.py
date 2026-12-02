"""T3 one-time intake link: token shape and the values a patient may submit (pure)."""

import hashlib
import re
from dataclasses import dataclass
from uuid import UUID

from request_engine.modules.tenancy.domain.party_administrative_identifiers import (
    normalize_administrative_identifier_issuer,
    normalize_administrative_identifier_value,
)
from request_engine.modules.tenancy.domain.party_identity import normalize_identity_document

INTAKE_FIELDS = ("cedula", "insurance")
MIN_EXPIRY_MINUTES = 15
MAX_EXPIRY_MINUTES = 72 * 60
DEFAULT_EXPIRY_MINUTES = 24 * 60
MAX_FAILED_ATTEMPTS = 10
_SECRET = re.compile(r"^[A-Za-z0-9_-]{43,64}$")


class IntakeValueInvalid(ValueError):
    """A submitted value is malformed; ``field`` names it (never its content)."""

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        super().__init__(f"{field}: {reason}")


@dataclass(frozen=True, slots=True)
class IntakeToken:
    """``<organization uuid hex>.<secret>``: the tenant is resolved without a cross-tenant
    read; only the SHA-256 of the 256-bit secret is stored."""

    organization_id: UUID
    secret: str

    def render(self) -> str:
        return f"{self.organization_id.hex}.{self.secret}"

    @property
    def secret_hash(self) -> str:
        return hashlib.sha256(self.secret.encode("ascii")).hexdigest()


def parse_intake_token(raw: str) -> IntakeToken | None:
    organization, separator, secret = raw.strip().partition(".")
    if not separator or len(organization) != 32 or not _SECRET.fullmatch(secret):
        return None
    try:
        return IntakeToken(UUID(hex=organization), secret)
    except ValueError:
        return None


def normalize_intake_fields(fields: tuple[str, ...]) -> tuple[str, ...]:
    unique = tuple(dict.fromkeys(field.strip() for field in fields))
    if not 1 <= len(unique) <= len(INTAKE_FIELDS) or set(unique) - set(INTAKE_FIELDS):
        raise ValueError("fields must name cedula and/or insurance")
    return tuple(field for field in INTAKE_FIELDS if field in unique)


@dataclass(frozen=True, slots=True)
class IntakeInsurance:
    issuer: str
    normalized_issuer: str
    member_id: str
    normalized_member_id: str


def normalize_intake_cedula(value: str) -> str:
    try:
        return normalize_identity_document("cedula", value)
    except ValueError:
        raise IntakeValueInvalid("cedula", "must be 11 digits") from None


def normalize_intake_insurance(issuer: str, member_id: str) -> IntakeInsurance:
    issuer = issuer.strip()
    member_id = member_id.strip()
    if not 1 <= len(issuer) <= 128:
        raise IntakeValueInvalid("insurance_issuer", "must have 1..128 characters")
    if not 1 <= len(member_id) <= 64:
        raise IntakeValueInvalid("insurance_member_id", "must have 1..64 characters")
    try:
        return IntakeInsurance(
            issuer=issuer,
            normalized_issuer=normalize_administrative_identifier_issuer(issuer),
            member_id=member_id,
            normalized_member_id=normalize_administrative_identifier_value(member_id),
        )
    except ValueError:
        raise IntakeValueInvalid("insurance_member_id", "is not a valid member number") from None
