"""Security readings and observation intervals from the recorded paper pilots.

The pilots read, for each market they followed, the mint account and the
largest holders, and they were subscribed from `subscribed_at` to `released_at`.
Both are local files; this reads them and writes `wi_market_security` and
`wi_market_watches` (idempotent). No provider is asked. The verdict applies
the pilots' own entry conditions (`streampaper.security_check`): mint and
freeze authority gone, no restrictive or unknown token extension, holders
read, and at most `MAX_TOP10_SHARE` outside the curve.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.papertrading import pilot_dirs
from src.solana.wallets import sql as t
from src.solana.wallets.research import rules
from src.solana.wallets.store import insert_ignore

RULES: Final = "wi-security-v1"
CHAIN: Final = "solana"
MAX_FILE_BYTES: Final = 64 * 1024 * 1024


def _time(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def judge(mint: Mapping[str, Any] | None, holders: Mapping[str, Any] | None) -> dict[str, Any]:
    """PASS, FAIL or UNKNOWN from the two readings; a missing one is UNKNOWN."""
    failed: list[str] = []
    missing: list[str] = []
    if mint is None:
        missing.append("MINT_NOT_READ")
    else:
        if mint.get("mint_authority") is not None:
            failed.append("MINT_AUTHORITY_ACTIVE")
        if mint.get("freeze_authority") is not None:
            failed.append("FREEZE_AUTHORITY_ACTIVE")
        if mint.get("restrictive_extensions"):
            failed.append("RESTRICTIVE_EXTENSION")
        if mint.get("unknown_extensions"):
            failed.append("UNKNOWN_EXTENSION")
    top10 = (holders or {}).get("top10_share_excl_curve")
    if top10 is None:
        missing.append("HOLDERS_NOT_READ")
    elif Decimal(str(top10)) > Decimal(rules.MAX_TOP10_SHARE):
        failed.append("HOLDER_CONCENTRATION")
    verdict = "FAIL" if failed else "UNKNOWN" if missing else "PASS"
    return {"verdict": verdict, "reasons": failed + missing}


def security_rows(document: Mapping[str, Any], source: str, now: datetime) -> list[dict[str, Any]]:
    rows = []
    for launch in (document.get("bundle") or {}).get("launches") or []:
        readings = [
            o
            for o in launch.get("observations") or []
            if o.get("kind") in ("MINT_READ", "HOLDER_READ") and o.get("status") == "DECODED"
        ]
        readings.sort(key=lambda o: str(o["known_at"]))
        mint: Mapping[str, Any] | None = None
        holders: Mapping[str, Any] | None = None
        claim: Mapping[str, Any] = next(
            (o for o in launch.get("observations") or [] if o.get("kind") == "NEW_TOKEN_CLAIM"),
            {},
        )
        for item in readings:
            if item["kind"] == "MINT_READ":
                mint = item["facts"]
            else:
                holders = item["facts"]
            result = judge(mint, holders)
            known = _time(item["known_at"])
            address = str(launch["mint"])
            key = hashlib.sha256(f"{RULES}|{source}|{address}|{known}".encode()).hexdigest()
            facts = {
                "mint_authority": (mint or {}).get("mint_authority"),
                "freeze_authority": (mint or {}).get("freeze_authority"),
                "extensions": (mint or {}).get("extensions"),
                "top10_share_excl_curve": (holders or {}).get("top10_share_excl_curve"),
                "top1_share_excl_curve": (holders or {}).get("top1_share_excl_curve"),
                "creator_among_top": (holders or {}).get("creator_among_top"),
                "scope": (holders or {}).get("scope"),
                "creator": (claim.get("facts") or {}).get("creator"),
                "detected_at": launch.get("first_detected_at"),
            }
            rows.append(
                {
                    "evidence_key": key,
                    "chain": CHAIN,
                    "mint": address,
                    "known_at": known,
                    "source_key": source,
                    "verdict": result["verdict"],
                    "reasons": result["reasons"],
                    "facts": facts,
                    "rules_version": RULES,
                    "recorded_at": now,
                    "is_fixture": bool(launch.get("is_fixture", False)),
                }
            )
    return rows


def watch_rows(document: Mapping[str, Any], source: str, now: datetime) -> list[dict[str, Any]]:
    rows = []
    for follow in document.get("follows") or []:
        start, end = follow.get("subscribed_at"), follow.get("released_at")
        mint = (follow.get("launch") or {}).get("mint")
        if not start or not end or not mint:
            continue
        key = watch_key(mint, source, _time(start))
        rows.append(
            {
                "watch_key": key,
                "chain": CHAIN,
                "mint": mint,
                "source_key": source,
                "subscribed_at": _time(start),
                "ended_at": _time(end),
                "end_reason": str(follow.get("release_reason") or "UNKNOWN")[:40],
                "messages": int(follow.get("frames") or 0),
                "trades": 0,
                "recorded_at": now,
                "is_fixture": False,
            }
        )
    return rows


def watch_key(mint: str, source: str, start: datetime) -> str:
    return hashlib.sha256(f"{CHAIN}|{mint}|{source}|{start.isoformat()}".encode()).hexdigest()


async def import_pilots(
    sessions: async_sessionmaker[AsyncSession], root: Path, *, now: datetime
) -> dict[str, Any]:
    """Every readable pilot result under `root`; a file already read is skipped."""
    report: dict[str, Any] = {"pilots": 0, "security": 0, "watches": 0, "skipped": []}
    async with sessions() as session:
        done = set(
            (await session.execute(select(t.market_security.c.source_key).distinct()))
            .scalars()
            .all()
        ) | set(
            (await session.execute(select(t.market_watches.c.source_key).distinct()))
            .scalars()
            .all()
        )
    for path in pilot_dirs(root):
        source = f"pilot:{path.name}"
        file = path / "result.json"
        if source in done:
            continue
        if not file.is_file() or file.stat().st_size > MAX_FILE_BYTES:
            report["skipped"].append({"pilot": path.name, "reason": "NO_RESULT"})
            continue
        try:
            document = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report["skipped"].append({"pilot": path.name, "reason": "UNREADABLE"})
            continue
        security = security_rows(document, source, now)
        watches = watch_rows(document, source, now)
        async with sessions.begin() as session:
            for row in security:
                await insert_ignore(session, t.market_security, row, ["evidence_key"])
            for row in watches:
                await insert_ignore(session, t.market_watches, row, ["watch_key"])
        report["pilots"] += 1
        report["security"] += len(security)
        report["watches"] += len(watches)
    return report
