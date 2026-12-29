"""The questions of the market segments, fixed before any forward signal is counted. Pure.

A separate document beside the frozen strategy research: it changes none of its
rules, samples or results. It takes effect only when an operator freezes it, and
only signals after that moment may answer it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.markets import rules, segments, store
from src.solana.wallets.research import rules as research

FAMILY: Final = "mi-hypotheses-1"
KEY: Final = "hypotheses"
HYPOTHESES: Final = (
    {
        "id": "S1",
        "question": "Ist der mittlere Nettoertrag je Position in etablierten Token höher als in "
        "frischen Launches?",
        "left": "ESTABLISHED",
        "right": "FRESH",
        "variants": ["A2", "B3_60", "C", "M"],
    },
    {
        "id": "S2",
        "question": "Ist der mittlere Nettoertrag je Position in dauerhaft aktiven Token höher als "
        "in jungen Token?",
        "left": "PERSISTENT",
        "right": "YOUNG",
        "variants": ["A2", "B3_60", "C", "M"],
    },
    {
        "id": "S3",
        "question": "Ist der Nettoertrag in älteren liquiden Token nach Kosten größer als null?",
        "left": "OLDER_LIQUID",
        "right": None,
        "variants": ["A2", "B3_60", "C", "M"],
    },
    {
        "id": "S4",
        "question": "Ist der Anteil belegter Ein- und Ausstiege in etablierten Token höher als in "
        "frischen Launches?",
        "left": "ESTABLISHED",
        "right": "FRESH",
        "variants": ["ALL"],
    },
)


class FreezeRefused(ValueError):
    """Without an operator, or a second time with other rules."""


def document() -> dict[str, Any]:
    return {
        "family": FAMILY,
        "hypotheses": list(HYPOTHESES),
        "segments": segments.VERSION,
        "classes": rules.VERSION,
        "research": research.PROTOCOL,
        "primary": research.PRIMARY,
        "minimum": {"tokens": segments.MIN_TOKENS, "positions": segments.MIN_POSITIONS},
        "test": "Bootstrap über Token, 90-%-Intervall, Benjamini-Hochberg über alle Vergleiche "
        "mit q = 0,10",
    }


DIGEST: Final = hashlib.sha256(json.dumps(document(), sort_keys=True).encode()).hexdigest()[:12]
PROTOCOL: Final = f"{FAMILY}:{DIGEST}"


async def frozen(session: AsyncSession) -> dict[str, Any] | None:
    value = await store.get_state(session, KEY)
    return dict(value) if isinstance(value, dict) else None


async def freeze(
    sessions: async_sessionmaker[AsyncSession], *, operator: str, now: datetime
) -> dict[str, Any]:
    if not operator.strip():
        raise FreezeRefused("OPERATOR_REQUIRED")
    async with sessions.begin() as session:
        known = await frozen(session)
        if known is not None:
            if known["protocol"] != PROTOCOL:
                raise FreezeRefused(f"ALREADY_FROZEN: {known['protocol']}")
            return known
        body = {
            "protocol": PROTOCOL,
            "frozen_at": now.isoformat(),
            "operator": operator[:80],
            "document": document(),
        }
        await store.set_state(session, KEY, body, now)
        return body
