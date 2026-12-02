"""Write the notification purpose contract consumed by apps/channels (N0).

Usage: ``uv run python scripts/dev/export_notification_purposes.py [--check]``.
The content comes from ``communications/domain/purpose_catalog.py`` (source of truth);
``--check`` fails when the committed file is stale (``tests/unit/communications``
runs the same comparison).
"""

import json
import sys
from pathlib import Path

from request_engine.modules.communications.domain.purpose_catalog import catalog_contract

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs/contracts/notification-purposes.json"


def render() -> str:
    return json.dumps(catalog_contract(), indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    content = render()
    if "--check" in argv:
        current = CONTRACT_PATH.read_text(encoding="utf-8") if CONTRACT_PATH.exists() else ""
        if current != content:
            print(f"{CONTRACT_PATH} is stale; run without --check", file=sys.stderr)
            return 1
        return 0
    CONTRACT_PATH.write_text(content, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
