"""Time sources of a launch, each with its quality; creation time never guessed.

A launch has up to three kinds of time, and they answer different questions:

1. CREATION (`created_at`): when the create transaction landed on chain. The
   only accepted basis is the chain's own block time (`BLOCK_TIME`, from a
   decoded transaction read); it is ON_CHAIN quality. Without it the creation
   time is UNKNOWN.
2. PROVIDER CLAIM (`claim_received_at`): when the provider's message about the
   launch arrived here. It is a provider statement at `processed` commitment,
   not a creation time.
3. OBSERVATION (`first_detected_at`): when this host first recorded the launch.
   It bounds the creation time from above only ("created no later than"),
   assuming the host clock is right; it is never shown as the creation time.

Strategy for the missing creation times (documented in
docs/solana-cockpit-intelligence.md): keep the three apart, show the upper
bound where creation is unknown, and fill creation only from a future
approved block-time read; nothing is back-filled or estimated here.
"""

from datetime import datetime
from typing import Any, Final

from src.solana.discovery.store import LaunchRecord
from src.solana.intelligence.runs import aware

ON_CHAIN_BASES: Final = frozenset({"BLOCK_TIME"})


def time_sources(record: LaunchRecord, claim_received_at: datetime | None = None) -> dict[str, Any]:
    created = aware(record.created_at) if record.created_at else None
    basis = record.created_at_basis.value if record.created_at_basis else None
    on_chain = created is not None and basis in ON_CHAIN_BASES
    observed = aware(record.first_detected_at)
    return {
        "creation": {
            "at": created.isoformat() if on_chain and created else None,
            "basis": basis if on_chain else None,
            "quality": "ON_CHAIN" if on_chain else "UNKNOWN",
            "reason": None if on_chain else "NO_BLOCK_TIME_READ",
        },
        "created_no_later_than": None if on_chain else observed.isoformat(),
        "upper_bound_basis": None if on_chain else "FIRST_DETECTED_AT (host clock)",
        "claim_received_at": aware(claim_received_at).isoformat() if claim_received_at else None,
        "claim_basis": "PROVIDER_CLAIM (processed commitment)" if claim_received_at else None,
        "observed_at": observed.isoformat(),
        "observed_basis": "FIRST_DETECTED_AT",
        "note": "Observation time is an upper bound of the creation time, never the creation time.",
    }


def summarise(records: list[LaunchRecord], claimed: int) -> dict[str, Any]:
    on_chain = sum(
        1
        for record in records
        if record.created_at is not None
        and record.created_at_basis is not None
        and record.created_at_basis.value in ON_CHAIN_BASES
    )
    return {
        "launches": len(records),
        "creation_on_chain": on_chain,
        "creation_unknown": len(records) - on_chain,
        "upper_bound_only": len(records) - on_chain,
        "sources": [
            {
                "source": "BLOCK_TIME",
                "meaning": "CREATION",
                "quality": "ON_CHAIN",
                "available_for": on_chain,
            },
            {
                "source": "PROVIDER_CLAIM",
                "meaning": "PROVIDER_STATEMENT",
                "quality": "PROVIDER_STATED",
                "available_for": claimed,
            },
            {
                "source": "FIRST_DETECTED_AT",
                "meaning": "UPPER_BOUND_OF_CREATION",
                "quality": "HOST_CLOCK",
                "available_for": len(records),
            },
        ],
        "strategy": [
            "Creation time is only taken from an on-chain block time; otherwise UNKNOWN.",
            "Where it is unknown, the first observation is shown as an upper bound.",
            "Provider claim times are statements, not creation times.",
            "Missing creation times are filled only by a future approved block-time read.",
        ],
    }


__all__ = ["ON_CHAIN_BASES", "summarise", "time_sources"]
