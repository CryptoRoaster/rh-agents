"""A watch policy in words, for reports."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from src.solana.wallets.watchpolicy import WatchPolicy


def describe(policy: WatchPolicy) -> dict[str, Any]:
    return {**asdict(policy), "active": False}


__all__ = ["describe"]
