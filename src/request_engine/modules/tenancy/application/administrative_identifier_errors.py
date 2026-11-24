"""Typed failures for Party administrative identifier mutations."""

from uuid import UUID


class PartyAdministrativeIdentifierConflict(Exception):
    def __init__(
        self,
        *,
        kind: str,
        issuer: str,
        normalized_value: str,
        existing_party_id: UUID | None,
        conflict: str,
    ) -> None:
        owner = f"Party {existing_party_id}" if existing_party_id is not None else "another Party"
        message = (
            f"the Party already holds another active {kind} identifier from {issuer!r}"
            if conflict == "party_has_other_identifier"
            else f"{kind} identifier {normalized_value!r} from {issuer!r} belongs to {owner}"
        )
        super().__init__(message)
        self.kind = kind
        self.issuer = issuer
        self.normalized_value = normalized_value
        self.existing_party_id = existing_party_id
        # "party_has_other_identifier" | "value_held_by_other_party"
        self.conflict = conflict
