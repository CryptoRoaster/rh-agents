"""The consumer side of `rh-solana-evidence-v1`, validated independently of the writer.

The writer lives in `src.solana` and may not be imported here (and the reverse),
so the file is the interface. Everything is re-validated on load: the format,
the content digest, and every instant (timezone-aware). A bundle that fails any
check is refused as a whole rather than partially replayed.
"""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

FORMAT: Final = "rh-solana-evidence-v1"


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Observation(Frozen):
    kind: str
    # When the fact held on chain or at the provider; null when not recorded.
    event_time: AwareDatetime | None
    # When this system had it: the replay's point-in-time key.
    known_at: AwareDatetime
    basis: Literal["MEASURED", "PROVIDER_STATED", "DERIVED"]
    source: str
    status: str | None
    facts: dict[str, Any]


class Launch(Frozen):
    launch_id: str
    run_id: str | None
    network: str
    source: str
    curve_kind: str
    curve_account: str
    mint: str | None
    name: str | None
    symbol: str | None
    first_detected_at: AwareDatetime
    first_signature: str
    missing_at_detection: tuple[str, ...]
    is_fixture: bool
    observations: tuple[Observation, ...]


class Run(Frozen):
    run_id: str
    label: str
    mode: str
    is_fixture: bool
    scope_start: AwareDatetime
    started_at: AwareDatetime
    stopped_at: AwareDatetime | None
    stop_reason: str | None


class Outcome(Frozen):
    launch_id: str
    window_seconds: int
    due_at: AwareDatetime
    status: str
    measured_at: AwareDatetime | None
    measurement: dict[str, Any] | None
    quality: dict[str, Any] | None


class FundingEdge(Frozen):
    source: str
    target: str
    relation: str
    amount_raw: str | None
    occurred_at: AwareDatetime | None
    known_at: AwareDatetime | None
    finality: str | None
    evidence_quality: str | None
    is_fixture: bool


class CreatorRole(Frozen):
    address: str
    role: str
    launch_mint: str | None
    observed_at: AwareDatetime | None
    known_at: AwareDatetime | None
    verification: str | None


class Checkpoint(Frozen):
    address: str
    coverage: str | None
    known_at: AwareDatetime | None
    reached_start: bool | None
    is_fixture: bool


class Wallet(Frozen):
    available: bool
    # When the wallet memory became available (a schema-4 database's first
    # recorded funding history); None: for the whole bundle (a wallet memory
    # export, or a bundle written before the field existed).
    available_since: AwareDatetime | None = None
    schema_version: int | None = None
    funding_edges: tuple[FundingEdge, ...] = ()
    creator_roles: tuple[CreatorRole, ...] = ()
    checkpoints: tuple[Checkpoint, ...] = ()


class Source(Frozen):
    discovery_schema: int
    wallet_schema: int | None
    excluded: tuple[str, ...]


class Bundle(Frozen):
    format: Literal["rh-solana-evidence-v1"]
    source: Source
    runs: tuple[Run, ...]
    launches: tuple[Launch, ...]
    outcomes: tuple[Outcome, ...] = Field(repr=False)
    wallet: Wallet
    exported_at: AwareDatetime
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class BundleRefused(ValueError):
    """The file is not a valid, untampered evidence export."""


def content_digest(raw: dict[str, Any]) -> str:
    content = {
        key: value for key, value in raw.items() if key not in {"exported_at", "content_sha256"}
    }
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def parse(raw: dict[str, Any]) -> Bundle:
    if raw.get("format") != FORMAT:
        raise BundleRefused(f"Unsupported evidence format {raw.get('format')!r}")
    if content_digest(raw) != raw.get("content_sha256"):
        raise BundleRefused("Content digest mismatch: the bundle was altered or truncated")
    try:
        return Bundle.model_validate(raw)
    except ValidationError as error:
        first = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors()[:3]
        )
        raise BundleRefused(
            f"Invalid evidence bundle ({error.error_count()} errors): {first}"
        ) from None


def load(path: Path) -> Bundle:
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise BundleRefused(f"Unreadable evidence bundle: {error}") from error
    if not isinstance(raw, dict):
        raise BundleRefused("An evidence bundle is a JSON object")
    return parse(raw)


def instant(value: datetime) -> str:
    return value.isoformat()
