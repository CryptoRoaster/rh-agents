"""Owner-only, content-addressed JSON outputs of the offline studies.

Every offline study (selection, event replay, strategy, budget simulation,
model tasks) writes aggregates through this one helper: outside the repository
(`store.root`), mode 0600, never overwritten with other content, with a digest
over everything but the write time. Addresses and signatures never belong in
such an output; the studies emit counts, shares and pseudonymous keys only.
"""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.offline import store


class OutputRefused(RuntimeError):
    """A protected output that exists with other content."""


def digest(content: dict[str, Any]) -> str:
    text = json.dumps(content, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def sealed(content: dict[str, Any]) -> dict[str, Any]:
    """The content with its own digest (over everything else) added."""
    body = {key: value for key, value in content.items() if key != "content_sha256"}
    return {**body, "content_sha256": digest(body)}


def write(out: str | Path, prefix: str, content: dict[str, Any]) -> Path:
    """Write one sealed study output owner-only below `out` (never in the repository)."""
    result = sealed(content)
    target = store.root(out) / "studies"
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not prefix.replace("-", "").isalnum():
        raise OutputRefused("prefix must be alphanumeric with dashes")
    path = target / f"{prefix}-{result['content_sha256'][:12]}.json"
    if path.exists():
        existing = json.loads(path.read_text())
        existing.pop("written_at", None)
        if (
            digest({k: v for k, v in existing.items() if k != "content_sha256"})
            != result["content_sha256"]
        ):
            raise OutputRefused(f"{path} exists with other content")
        return path
    stamped = {**result, "written_at": datetime.now(UTC).isoformat()}
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(stamped, indent=2, sort_keys=True, default=str) + "\n")
    return path


__all__ = ["OutputRefused", "digest", "sealed", "write"]
