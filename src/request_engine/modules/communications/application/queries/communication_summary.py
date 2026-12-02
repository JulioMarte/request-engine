"""Owner dashboard summary of transactional communications (E11)."""

from dataclasses import dataclass, field


def _counts() -> dict[str, int]:
    return {}


@dataclass(slots=True)
class PurposeSummary:
    purpose: str
    total: int = 0
    by_task_status: dict[str, int] = field(default_factory=_counts)
    by_delivery_status: dict[str, int] = field(default_factory=_counts)
