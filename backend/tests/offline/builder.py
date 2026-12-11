"""SYNTHETIC evidence bundles for the offline tests.

Every value here is made up to exercise one rule; none describes a real token.
The real-data milestone runs on an export of the recorded observations instead
(docs/agent-intelligence-foundation.md).
"""

import copy
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from src.offline.contract import Bundle, content_digest, parse

T0 = datetime(2026, 12, 6, 19, 20, tzinfo=UTC)
SUPPLY = "1000000000000000"


def at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def observation(
    kind: str,
    seconds: float,
    *,
    status: str | None = "DECODED",
    basis: str = "MEASURED",
    **facts: Any,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "event_time": None,
        "known_at": at(seconds),
        "basis": basis,
        "source": f"synthetic:{kind}",
        "status": status,
        "facts": facts,
    }


def claim(
    seconds: float = 0.2, creator: str = "CreatorA", initial_buy: str = "1000000"
) -> dict[str, Any]:
    return observation(
        "NEW_TOKEN_CLAIM",
        seconds,
        status="processed",
        basis="PROVIDER_STATED",
        creator=creator,
        initial_buy_tokens=initial_buy,
    )


def finality(seconds: float = 25, status: str = "FINALIZED") -> dict[str, Any]:
    return observation("FINALITY_CHECK", seconds, status=status, observed_commitment="processed")


def mint(
    seconds: float = 16,
    *,
    mint_authority: str | None = None,
    freeze_authority: str | None = None,
    restrictive: tuple[str, ...] = (),
    unknown: tuple[str, ...] = (),
) -> dict[str, Any]:
    return observation(
        "MINT_READ",
        seconds,
        decimals=6,
        supply_raw=SUPPLY,
        mint_authority=mint_authority,
        freeze_authority=freeze_authority,
        restrictive_extensions=list(restrictive),
        unknown_extensions=list(unknown),
    )


def curve(
    seconds: float = 16, creator: str = "CreatorA", quote: str = "1000000000"
) -> dict[str, Any]:
    return observation(
        "CURVE_READ",
        seconds,
        creator=creator,
        complete=False,
        real_quote_reserves=quote,
        virtual_quote_reserves="30000000000",
        virtual_token_reserves="1073000000000000",
        token_total_supply=SUPPLY,
    )


def holders(
    seconds: float = 310, top10: str = "0.15", creator_among_top: bool = False
) -> dict[str, Any]:
    return observation(
        "HOLDER_READ",
        seconds,
        top10_share_excl_curve=top10,
        creator_among_top=creator_among_top,
        scope="largest token accounts only (<= 20)",
    )


def score(
    seconds: float = 27, priority: str = "UNSCORED", coverage: str = "0.2000"
) -> dict[str, Any]:
    return observation(
        "DISCOVERY_SCORE",
        seconds,
        status="HIGH",
        basis="DERIVED",
        total=None,
        coverage=coverage,
        priority=priority,
        dimensions=[{"dimension": "SPEED", "status": "UNKNOWN", "reason": "TRADES_NOT_OBSERVED"}],
        unknown_reasons={"SPEED": "TRADES_NOT_OBSERVED"},
    )


def launch(
    label: str,
    *,
    detected: float = 0,
    observations: list[dict[str, Any]] | None = None,
    is_fixture: bool = False,
) -> dict[str, Any]:
    items = (
        observations
        if observations is not None
        else [claim(), curve(), mint(), finality(), score()]
    )
    shifted = []
    for item in items:
        moved = copy.deepcopy(item)
        moved["known_at"] = (
            datetime.fromisoformat(item["known_at"]) + timedelta(seconds=detected)
        ).isoformat()
        shifted.append(moved)
    return {
        "launch_id": str(uuid5(NAMESPACE_URL, f"synthetic-launch:{label}")),
        "run_id": "run-synthetic",
        "network": "mainnet-beta",
        "source": "PUMP_FUN",
        "curve_kind": "PUMP_BONDING_CURVE",
        "curve_account": f"Curve{label}",
        "mint": f"Mint{label}",
        "name": f"Synthetic {label}",
        "symbol": label.upper()[:10],
        "first_detected_at": at(detected),
        "first_signature": f"sig-{label}",
        "missing_at_detection": ["creator", "decimals", "supply"],
        "is_fixture": is_fixture,
        "observations": sorted(shifted, key=lambda item: item["known_at"]),
    }


def outcome(
    launch_id: str,
    window: int,
    *,
    detected: float = 0,
    change: str | None = "-0.10",
    status: str = "MEASURED",
    quality: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "launch_id": launch_id,
        "window_seconds": window,
        "due_at": at(detected + window),
        "status": status,
        "measured_at": at(detected + window + 5) if status == "MEASURED" else None,
        "measurement": None if change is None else {"price_change": change},
        "quality": quality,
    }


def raw(
    launches: list[dict[str, Any]],
    *,
    outcomes: list[dict[str, Any]] | None = None,
    wallet: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {
        "format": "rh-solana-evidence-v1",
        "source": {
            "discovery_schema": 3,
            "wallet_schema": None if wallet is None else 4,
            "excluded": ["synthetic"],
        },
        "runs": [
            {
                "run_id": "run-synthetic",
                "label": "SYNTHETIC",
                "mode": "LIVE_OBSERVE",
                "is_fixture": True,
                "scope_start": at(-60),
                "started_at": at(-60),
                "stopped_at": at(3600),
                "stop_reason": "DURATION_REACHED",
            }
        ],
        "launches": launches,
        "outcomes": outcomes or [],
        "wallet": wallet or {"available": False},
    }
    return {**content, "exported_at": at(90000), "content_sha256": content_digest(content)}


def bundle(launches: list[dict[str, Any]], **parts: Any) -> Bundle:
    return parse(raw(launches, **parts))
