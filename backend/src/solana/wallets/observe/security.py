"""One live security reading of a pump.fun market: two requests, one verdict.

    getTokenLargestAccounts(mint)                     the largest token accounts
    getMultipleAccounts(mint, curve, those accounts)  the mint, the market, the owners

The entry conditions are the recorded pilots' (`research.evidence.judge`), not
one looser: mint and freeze authority gone, no restrictive or unknown token
extension, holders read, at most `MAX_TOP10_SHARE` outside the curve. On top the
market itself must be what this research prices (the mint's own curve, quoted in
SOL, not Mayhem, not completed): anything else is rejected with its reason.

A reading counts from the moment its last answer arrived (`known_at`) and never
before. What was not read is listed as missing and leaves the verdict UNKNOWN.
Facts that are no entry condition (the creator's holding, wallets linked to it,
earlier launches) are recorded as risks beside the verdict.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Final, cast

from src.solana.accounts import (
    AccountLayoutError,
    CurveFacts,
    MintFacts,
    decode_bonding_curve,
    decode_mint,
    decode_token_account,
    is_bonding_curve_of,
)
from src.solana.live.enrichment import holder_facts
from src.solana.programs import PUMP_FUN_PROGRAM, WRAPPED_SOL_MINT
from src.solana.wallets.address import CurvePoint, curve_point
from src.solana.wallets.research import rules
from src.solana.wallets.research.evidence import CHAIN, judge

RULES: Final = "wi-security-v1+live1"
ORIGIN: Final = "helius:getTokenLargestAccounts+getMultipleAccounts"
MAX_HOLDERS: Final = 20
CREDITS_PER_READING: Final = 2  # one of each method, reserved at 1 credit

VERIFIED: Final = "SECURITY_VERIFIED"
REJECTED: Final = "SECURITY_REJECTED"
INCOMPLETE: Final = "SECURITY_INCOMPLETE"
STALE: Final = "SECURITY_STALE"
UNKNOWN: Final = "SECURITY_UNKNOWN"
STATES: Final = (VERIFIED, REJECTED, INCOMPLETE, STALE, UNKNOWN)


def state_of(
    verdict: str | None,
    known_at: datetime | None,
    moment: datetime,
    max_age: int = rules.SECURITY_MAX_AGE_SECONDS,
) -> str:
    """What a reading says at `moment`. A later reading says nothing about it."""
    if verdict is None or known_at is None or known_at > moment:
        return UNKNOWN
    if verdict == "FAIL":
        return REJECTED
    if verdict != "PASS":
        return INCOMPLETE
    return VERIFIED if (moment - known_at).total_seconds() <= max_age else STALE


def raw(account: Mapping[str, Any] | None) -> bytes | None:
    if account is None:
        return None
    try:
        return base64.b64decode(str(account["data"]), validate=True)
    except (binascii.Error, ValueError, KeyError):
        return None


def curve_of(account: Mapping[str, Any] | None) -> CurveFacts | None:
    data = raw(account)
    if account is None or data is None or account.get("owner") != PUMP_FUN_PROGRAM:
        return None
    try:
        return decode_bonding_curve(data)
    except AccountLayoutError:
        return None


def market_faults(mint: str, curve_address: str, curve: CurveFacts | None) -> list[str]:
    """Why this is not a market the research prices."""
    if curve is None:
        return []
    faults = []
    if not is_bonding_curve_of(curve_address, mint):
        faults.append("CURVE_NOT_OF_THIS_MINT")
    if curve.quote_mint not in (None, WRAPPED_SOL_MINT):
        faults.append("QUOTE_NOT_SOL")
    if curve.is_mayhem_mode:
        faults.append("MAYHEM_MARKET")
    if curve.complete:
        faults.append("CURVE_COMPLETE")
    return faults


def owner_kind(owner: str | None, curve_address: str) -> str:
    if owner is None:
        return "UNKNOWN"
    if owner == curve_address:
        return "CURVE_VAULT"
    return "PROGRAM_OWNED" if curve_point(owner) is CurvePoint.OFF_CURVE else "WALLET"


def reading(
    *,
    mint: str,
    curve_address: str,
    creator: str | None,
    largest: Mapping[str, Any] | None,
    accounts: Mapping[str, Mapping[str, Any] | None] | None,
    accounts_slot: int | None,
    known_at: datetime,
    source_key: str,
    risks: Mapping[str, Any] | None = None,
    fixture: bool = False,
) -> dict[str, Any]:
    """The `wi_market_security` row of one reading; whatever is absent stays missing."""
    limitations = ["nur die bis zu 20 größten Token-Konten; kleinere Bestände sind unbekannt"]
    mint_facts: MintFacts | None = None
    curve: CurveFacts | None = None
    held: list[tuple[str, int]] = [
        (str(a["address"]), int(a["amount"])) for a in (largest or {}).get("accounts") or []
    ][:MAX_HOLDERS]
    owners: list[str | None] = [None] * len(held)
    malformed = False
    if accounts is not None:
        account = accounts.get(mint)
        data = raw(account)
        if account is not None and data is not None:
            try:
                mint_facts = decode_mint(data, str(account["owner"]))
            except AccountLayoutError:
                malformed = True
        curve = curve_of(accounts.get(curve_address))
        for index, (address, _) in enumerate(held):
            token = accounts.get(address)
            payload = raw(token)
            if token is None or payload is None:
                continue
            try:
                facts = decode_token_account(payload, str(token["owner"]))
            except AccountLayoutError:
                continue
            owners[index] = facts.owner if facts.mint == mint else None
    creator = creator or (curve.creator if curve is not None else None)
    holders: dict[str, Any] | None = None
    if largest is not None and mint_facts is not None and any(o is not None for o in owners):
        record = SimpleNamespace(
            supply_raw=mint_facts.supply_raw, curve_account=curve_address, creator=creator
        )
        holders = holder_facts(cast(Any, record), held, owners, creator_detail=True)
        # An account whose owner was not read could be the curve's own vault:
        # it then counts as a holder, which can only make the share larger.
    mint_view = (
        None
        if mint_facts is None
        else {
            "mint_authority": mint_facts.mint_authority,
            "freeze_authority": mint_facts.freeze_authority,
            "restrictive_extensions": list(mint_facts.restrictive_extensions),
            "unknown_extensions": list(mint_facts.unknown_extensions),
        }
    )
    result = judge(mint_view, holders)
    reasons = list(result["reasons"])
    verdict = str(result["verdict"])
    if malformed:
        reasons.append("MINT_LAYOUT_UNKNOWN")
    faults = market_faults(mint, curve_address, curve)
    if faults:
        verdict, reasons = "FAIL", [*faults, *reasons]
    elif curve is None:
        reasons.append("CURVE_NOT_READ")
        verdict = verdict if verdict == "FAIL" else "UNKNOWN"
    missing = [r for r in reasons if r.endswith(("_NOT_READ", "_UNKNOWN"))]
    kinds: dict[str, int] = {}
    for owner in owners:
        kind = owner_kind(owner, curve_address)
        kinds[kind] = kinds.get(kind, 0) + 1
    facts_row: dict[str, Any] = {
        "mint_authority": None if mint_facts is None else mint_facts.mint_authority,
        "freeze_authority": None if mint_facts is None else mint_facts.freeze_authority,
        "token_program": None if mint_facts is None else mint_facts.token_program,
        "extensions": None if mint_facts is None else list(mint_facts.extensions),
        "supply": None if mint_facts is None else str(mint_facts.supply_raw),
        "top10_share_excl_curve": (holders or {}).get("top10_share_excl_curve"),
        "top1_share_excl_curve": (holders or {}).get("top1_share_excl_curve"),
        "creator": creator,
        "creator_among_top": (holders or {}).get("creator_among_top"),
        "creator_held_share": (holders or {}).get("creator_held_share"),
        "owner_kinds": kinds,
        "owners_unknown": (holders or {}).get("owners_unknown"),
        "market": None
        if curve is None
        else {
            "kind": "MAYHEM" if curve.is_mayhem_mode else "STANDARD",
            "real_sol": str(curve.real_quote_reserves),
            "real_tokens": str(curve.real_token_reserves),
            "complete": curve.complete,
        },
        "risks": dict(risks or {}),
        "slot": accounts_slot,
        "holders_slot": (largest or {}).get("slot"),
        "origin": ORIGIN,
        "valid_until": (known_at + timedelta(seconds=rules.SECURITY_MAX_AGE_SECONDS)).isoformat(),
        "missing": missing,
        "limitations": limitations,
    }
    key = hashlib.sha256(f"{RULES}|{source_key}|{mint}|{known_at.isoformat()}".encode())
    return {
        "evidence_key": key.hexdigest(),
        "chain": CHAIN,
        "mint": mint,
        "known_at": known_at,
        "source_key": source_key,
        "verdict": verdict,
        "reasons": reasons,
        "facts": facts_row,
        "rules_version": RULES,
        "recorded_at": known_at,
        "is_fixture": fixture,
    }


def groups(mints: Sequence[str], size: int = 4) -> list[list[str]]:
    """Markets whose accounts fit one `getMultipleAccounts` (22 each, at most 100)."""
    return [list(mints[i : i + size]) for i in range(0, len(mints), size)]
