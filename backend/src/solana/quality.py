"""How much the stored evidence of a launch says: launch mode, price, liquidity, outcomes.

RH_SOLANA_DISCOVERY_DATA_QUALITY_01. Pure functions over curve account reads
(`outcomes.CurveSample`); nothing here reads a provider or writes a row.

**Launch mode.** pump.fun's official documentation (pump.fun/docs/mayhem-mode,
read 2026-12-07) describes Mayhem Mode as an AI agent trading a coin during its
first 24 hours; it "can only be enabled during coin creation, never after".
The pinned IDL (`idl/pump.json`, commit e244b35) carries it as
`BondingCurve.is_mayhem_mode`. A launch is therefore

- `MAYHEM` / `STANDARD` only from a decoded bonding-curve read whose account
  carries the field (an older, shorter account reads `false` by the
  documented default, which proves nothing);
- `UNKNOWN` without such a read, or when reads disagree.

Mayhem is a mode, not a verdict: nothing here labels a launch as fraud.

**Price.** The curve price is `virtual_quote / virtual_token` — a computed
marginal price, not an executable one (fees, slippage and one's own price
impact are not modelled: `EXECUTABLE_PRICE` is always NOT_ASSESSED). It is
explained by real reserves only when the virtual reserves moved together with
the real ones since creation:

    virtual_token − real_token = 1,073,000,000,000,000 − 793,100,000,000,000
    virtual_quote − real_quote = the curve's initial virtual quote reserves

(token amounts: the official `Global` example in `docs/PUMP_PROGRAM_README.md`,
commit e244b35; the initial virtual quote: the account's own
`initial_virtual_quote_reserves` where stored, else 30 SOL — the documented
`initial_virtual_sol_reserves` — for SOL-quoted curves only). Every one of the
707 open SOL-quoted standard curve reads of LIVE02 satisfies both; the Mayhem
reads keep the token offset but their quote offset differs (24 of 605 equal
30 SOL), i.e. their virtual quote reserves were set apart from trading
(`set_mayhem_virtual_params` / `UpdateMayhemVirtualParamsEvent` in the IDL).
A read is

- `VERIFIED`: both identities hold (the price follows real reserves);
- `VIRTUAL_ADJUSTED`: an identity fails — the price is computed correctly but
  includes virtual reserves no real reserve backs; it is not compared with
  trade-driven prices;
- `UNVERIFIED`: the initial virtual quote is unknown (a custom quote mint in a
  read that did not store the account field);
- `UNKNOWN`: no price (curve complete, virtual token reserves zero).

**Liquidity.** Only the real quote reserve is liquidity (what the curve can
pay out). Virtual reserves are never shown as exit liquidity. A complete curve
holds none; its later liquidity (an AMM pool) is not observed: UNKNOWN.

**Outcomes.** A measured window enters a comparison ranking only when the
launch is `STANDARD` and both its reference and end reads carry price
evidence: both `VERIFIED`, or both not `VIRTUAL_ADJUSTED` with the token
identity holding and an unchanged quote offset between the two reads (a
custom-quote curve). Every other window keeps its stored measurement and is
counted with its exclusion reasons — nothing is deleted, nothing is left out
of the statistics (no survivorship bias). A price change is an observation,
never a realisable result.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from src.solana.discovery.store import LaunchRecord
from src.solana.outcomes import (
    NOT_REALISABLE,
    CurveSample,
    OutcomeStatus,
    OutcomeWindow,
    select_samples,
)
from src.solana.programs import WRAPPED_SOL_MINT

RULES_VERSION: Final = "dq-v1"
# Official `Global` example values (docs/PUMP_PROGRAM_README.md, commit e244b35).
INITIAL_VIRTUAL_TOKEN_RESERVES: Final = 1_073_000_000_000_000
INITIAL_REAL_TOKEN_RESERVES: Final = 793_100_000_000_000
TOKEN_OFFSET: Final = INITIAL_VIRTUAL_TOKEN_RESERVES - INITIAL_REAL_TOKEN_RESERVES
DOCUMENTED_INITIAL_VIRTUAL_SOL: Final = 30_000_000_000
# Evidence older than this, at assessment time, is marked stale (not discarded).
STALE_AFTER: Final = timedelta(minutes=5)
POINT_SAMPLE_FLAG: Final = "PROVIDER_CLAIM_PUMPPORTAL"
EXECUTABLE_PRICE: Final = {
    "status": "NOT_ASSESSED",
    "reason": "No quote is simulated: fees, slippage and own price impact are not modelled.",
}


class LaunchMode(StrEnum):
    STANDARD = "STANDARD"
    MAYHEM = "MAYHEM"
    UNKNOWN = "UNKNOWN"


class PriceQuality(StrEnum):
    VERIFIED = "VERIFIED"
    VIRTUAL_ADJUSTED = "VIRTUAL_ADJUSTED"
    UNVERIFIED = "UNVERIFIED"
    UNKNOWN = "UNKNOWN"


class LiquidityQuality(StrEnum):
    REAL_RESERVES = "REAL_RESERVES"
    CURVE_CLOSED = "CURVE_CLOSED"
    UNKNOWN = "UNKNOWN"


class PriceEvidence(StrEnum):
    SUFFICIENT = "SUFFICIENT"
    INSUFFICIENT = "INSUFFICIENT"
    NOT_APPLICABLE = "NOT_APPLICABLE"


# --- one read -----------------------------------------------------------------------


@dataclass(frozen=True)
class ReadQuality:
    price: PriceQuality
    reasons: tuple[str, ...]
    token_offset_ok: bool | None
    quote_offset: int | None


def _initial_quote(sample: CurveSample) -> tuple[int | None, str]:
    if sample.initial_virtual_quote_raw is not None and sample.initial_virtual_quote_raw > 0:
        return sample.initial_virtual_quote_raw, "ACCOUNT_INITIAL_VIRTUAL_QUOTE"
    sol = sample.quote_basis == "IDL_DEFAULT_SOL" or sample.quote_mint == WRAPPED_SOL_MINT
    if sol:
        return DOCUMENTED_INITIAL_VIRTUAL_SOL, "DOCUMENTED_INITIAL_VIRTUAL_SOL"
    return None, "INITIAL_VIRTUAL_QUOTE_UNKNOWN"


def read_quality(sample: CurveSample) -> ReadQuality:
    """Whether one read's computed price is explained by its real reserves."""
    reserves = (
        sample.virtual_quote_raw,
        sample.virtual_token_raw,
        sample.liquidity_quote_raw,
        sample.real_token_raw,
    )
    if sample.complete:
        return ReadQuality(PriceQuality.UNKNOWN, ("CURVE_COMPLETE",), None, None)
    if sample.price is None or sample.virtual_token_raw == 0:
        return ReadQuality(PriceQuality.UNKNOWN, ("VIRTUAL_TOKEN_RESERVES_ZERO",), None, None)
    if any(value is None for value in reserves):
        return ReadQuality(PriceQuality.UNVERIFIED, ("RESERVES_NOT_STORED",), None, None)
    vq, vt, rq, rt = (int(value) for value in reserves)  # type: ignore[arg-type]
    token_ok = vt - rt == TOKEN_OFFSET
    quote_offset = vq - rq
    initial, basis = _initial_quote(sample)
    reasons = [basis]
    if not token_ok:
        reasons.append("VIRTUAL_TOKEN_DIVERGES_FROM_REAL")
    if initial is not None and quote_offset != initial:
        reasons.append("VIRTUAL_QUOTE_DIVERGES_FROM_REAL")
    if not token_ok or (initial is not None and quote_offset != initial):
        return ReadQuality(PriceQuality.VIRTUAL_ADJUSTED, tuple(reasons), token_ok, quote_offset)
    if initial is None:
        return ReadQuality(PriceQuality.UNVERIFIED, tuple(reasons), token_ok, quote_offset)
    return ReadQuality(PriceQuality.VERIFIED, tuple(reasons), token_ok, quote_offset)


def liquidity_quality(sample: CurveSample | None) -> tuple[LiquidityQuality, tuple[str, ...]]:
    if sample is None:
        return LiquidityQuality.UNKNOWN, ("NO_DECODED_CURVE_READ",)
    if sample.complete:
        return LiquidityQuality.CURVE_CLOSED, ("CURVE_COMPLETE_LIQUIDITY_LEFT_THE_CURVE",)
    if sample.liquidity_quote_raw is None:
        return LiquidityQuality.UNKNOWN, ("REAL_QUOTE_RESERVES_NOT_STORED",)
    sol = sample.quote_basis == "IDL_DEFAULT_SOL" or sample.quote_mint == WRAPPED_SOL_MINT
    reasons = ["REAL_QUOTE_RESERVES" if sol else "REAL_RESERVES_IN_CUSTOM_QUOTE_UNITS"]
    if sample.quote_basis == "IDL_DEFAULT_SOL":
        reasons.append("QUOTE_SOL_BY_IDL_DEFAULT")
    return LiquidityQuality.REAL_RESERVES, tuple(reasons)


# --- one launch -----------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchQuality:
    launch_id: UUID
    mode: LaunchMode
    mode_basis: str
    mode_evidence_at: datetime | None
    mode_evidence_slot: int | None
    mode_reads: int
    latest: CurveSample | None
    price: PriceQuality
    price_reasons: tuple[str, ...]
    liquidity: LiquidityQuality
    liquidity_reasons: tuple[str, ...]
    stale: bool
    reads: int

    @property
    def reasons(self) -> tuple[str, ...]:
        extra = ("EVIDENCE_STALE",) if self.stale else ()
        return tuple(dict.fromkeys((*self.price_reasons, *self.liquidity_reasons, *extra)))

    def as_json(self) -> dict[str, Any]:
        latest = self.latest
        return {
            "rules_version": RULES_VERSION,
            "launch_mode": self.mode.value,
            "mode_basis": self.mode_basis,
            "mode_evidence_at": self.mode_evidence_at.isoformat()
            if self.mode_evidence_at
            else None,
            "mode_evidence_slot": self.mode_evidence_slot,
            "mode_reads": self.mode_reads,
            "reserves": None
            if latest is None
            else {
                "real_quote_raw": _text(latest.liquidity_quote_raw),
                "real_token_raw": _text(latest.real_token_raw),
                "virtual_quote_raw": _text(latest.virtual_quote_raw),
                "virtual_token_raw": _text(latest.virtual_token_raw),
                "quote_mint": latest.quote_mint,
                "quote_basis": latest.quote_basis,
                "evidence_at": latest.read_at.isoformat(),
                "evidence_slot": latest.slot,
                "note": "Only real reserves are liquidity; virtual reserves are curve "
                "parameters, never exit liquidity.",
            },
            "price_quality": self.price.value,
            "price_reasons": list(self.price_reasons),
            "liquidity_quality": self.liquidity.value,
            "liquidity_reasons": list(self.liquidity_reasons),
            "evidence_stale": self.stale,
            "executable_price": EXECUTABLE_PRICE,
            "curve_reads": self.reads,
        }


def _text(value: int | None) -> str | None:
    return None if value is None else str(value)


def assess_launch(
    launch_id: UUID, samples: Sequence[CurveSample], *, now: datetime
) -> LaunchQuality:
    ordered = sorted(samples, key=lambda item: (item.read_at, item.slot or 0))
    with_mode = [item for item in ordered if item.is_mayhem_mode is not None]
    modes = {item.is_mayhem_mode for item in with_mode}
    if not ordered:
        mode, basis = LaunchMode.UNKNOWN, "NO_DECODED_CURVE_READ"
    elif not with_mode:
        mode, basis = LaunchMode.UNKNOWN, "MODE_FIELD_NOT_IN_ACCOUNT"
    elif len(modes) > 1:
        mode, basis = LaunchMode.UNKNOWN, "MODE_READS_DISAGREE"
    else:
        mode = LaunchMode.MAYHEM if modes.pop() else LaunchMode.STANDARD
        basis = "BONDING_CURVE_ACCOUNT_IS_MAYHEM_MODE"
    first = with_mode[0] if with_mode and mode != LaunchMode.UNKNOWN else None
    latest = ordered[-1] if ordered else None
    price_reasons: tuple[str, ...]
    if latest is None:
        price, price_reasons = PriceQuality.UNKNOWN, ("NO_DECODED_CURVE_READ",)
    else:
        quality = read_quality(latest)
        price, price_reasons = quality.price, quality.reasons
    liquidity, liquidity_reasons = liquidity_quality(latest)
    return LaunchQuality(
        launch_id=launch_id,
        mode=mode,
        mode_basis=basis,
        mode_evidence_at=first.read_at if first else None,
        mode_evidence_slot=first.slot if first else None,
        mode_reads=len(with_mode),
        latest=latest,
        price=price,
        price_reasons=price_reasons,
        liquidity=liquidity,
        liquidity_reasons=liquidity_reasons,
        stale=latest is not None and now - latest.read_at > STALE_AFTER,
        reads=len(ordered),
    )


# --- one outcome window -----------------------------------------------------------------


@dataclass(frozen=True)
class OutcomeQuality:
    launch_id: UUID
    window_seconds: int
    status: str
    mode: LaunchMode
    price_evidence: PriceEvidence
    comparable: bool
    reasons: tuple[str, ...]
    reference_price: PriceQuality | None = None
    end_price: PriceQuality | None = None
    reference_real_quote_raw: int | None = None
    end_real_quote_raw: int | None = None
    price_change: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "rules_version": RULES_VERSION,
            "window_seconds": self.window_seconds,
            "status": self.status,
            "launch_mode": self.mode.value,
            "price_evidence": self.price_evidence.value,
            "comparable": self.comparable,
            "exclusion_reasons": list(self.reasons),
            "reference_price_quality": self.reference_price.value if self.reference_price else None,
            "end_price_quality": self.end_price.value if self.end_price else None,
            "reference_real_quote_raw": _text(self.reference_real_quote_raw),
            "end_real_quote_raw": _text(self.end_real_quote_raw),
            "price_change": self.price_change,
            "note": NOT_REALISABLE,
        }


def _pair_evidence(
    reference: CurveSample, end: CurveSample
) -> tuple[PriceEvidence, PriceQuality, PriceQuality, list[str]]:
    first, last = read_quality(reference), read_quality(end)
    reasons: list[str] = []
    if first.price == PriceQuality.VERIFIED and last.price == PriceQuality.VERIFIED:
        return PriceEvidence.SUFFICIENT, first.price, last.price, reasons
    usable = {PriceQuality.VERIFIED, PriceQuality.UNVERIFIED}
    if (
        first.price in usable
        and last.price in usable
        and first.token_offset_ok
        and last.token_offset_ok
        and first.quote_offset is not None
        and first.quote_offset == last.quote_offset
    ):
        # A custom-quote curve: the initial virtual quote is unknown, but it is
        # one constant between the two reads, so the change follows real reserves.
        reasons.append("QUOTE_OFFSET_STABLE_BETWEEN_READS")
        return PriceEvidence.SUFFICIENT, first.price, last.price, reasons
    reasons += [f"REFERENCE_PRICE_{first.price.value}", f"END_PRICE_{last.price.value}"]
    if first.price in usable and last.price in usable:
        reasons.append("QUOTE_OFFSET_CHANGED_BETWEEN_READS")
    return PriceEvidence.INSUFFICIENT, first.price, last.price, reasons


def assess_outcome(
    window: OutcomeWindow,
    record: LaunchRecord,
    samples: Sequence[CurveSample],
    launch: LaunchQuality,
) -> OutcomeQuality:
    """The window's comparability; its stored status and measurement stay as they are."""
    status = window.status.value
    change = window.measurement.price_change if window.measurement is not None else None
    reasons: list[str] = []
    if launch.mode == LaunchMode.MAYHEM:
        reasons.append("MODE_MAYHEM")
    elif launch.mode == LaunchMode.UNKNOWN:
        reasons.append("MODE_UNKNOWN")
    if window.status != OutcomeStatus.MEASURED:
        return OutcomeQuality(
            launch_id=record.id,
            window_seconds=window.window_seconds,
            status=status,
            mode=launch.mode,
            price_evidence=PriceEvidence.NOT_APPLICABLE,
            comparable=False,
            reasons=(f"STATUS_{status}", *reasons),
            price_change=change,
        )
    if POINT_SAMPLE_FLAG not in record.flags:
        # Trade-based windows (Stage 02 / LIVE01) are not re-assessed here.
        return OutcomeQuality(
            launch_id=record.id,
            window_seconds=window.window_seconds,
            status=status,
            mode=launch.mode,
            price_evidence=PriceEvidence.INSUFFICIENT,
            comparable=False,
            reasons=(*reasons, "TRADE_BASED_PRICE_NOT_ASSESSED"),
            price_change=change,
        )
    reference, end = select_samples(window, record, samples)
    if reference is None or end is None:
        return OutcomeQuality(
            launch_id=record.id,
            window_seconds=window.window_seconds,
            status=status,
            mode=launch.mode,
            price_evidence=PriceEvidence.INSUFFICIENT,
            comparable=False,
            reasons=(*reasons, "SAMPLES_NOT_FOUND"),
            price_change=change,
        )
    evidence, first, last, pair_reasons = _pair_evidence(reference, end)
    reasons += pair_reasons
    if change is None:
        reasons.append("PRICE_CHANGE_UNKNOWN")
    comparable = (
        launch.mode == LaunchMode.STANDARD
        and evidence == PriceEvidence.SUFFICIENT
        and change is not None
    )
    return OutcomeQuality(
        launch_id=record.id,
        window_seconds=window.window_seconds,
        status=status,
        mode=launch.mode,
        price_evidence=evidence,
        comparable=comparable,
        reasons=tuple(reasons),
        reference_price=first,
        end_price=last,
        reference_real_quote_raw=reference.liquidity_quote_raw,
        end_real_quote_raw=end.liquidity_quote_raw,
        price_change=change,
    )


# --- statistics and rankings ----------------------------------------------------------------


def _decimal(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _rank(values: Sequence[Decimal], percentile: int) -> str | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, -(-percentile * len(ordered) // 100) - 1)
    return format(ordered[min(index, len(ordered) - 1)], "f")


def distribution(values: Iterable[str | None]) -> dict[str, Any]:
    """Nearest-rank percentiles of observed price changes (exact decimals)."""
    numbers = [number for value in values if (number := _decimal(value)) is not None]
    return {
        "count": len(numbers),
        "min": _rank(numbers, 0) if numbers else None,
        "p10": _rank(numbers, 10),
        "p25": _rank(numbers, 25),
        "median": _rank(numbers, 50),
        "p75": _rank(numbers, 75),
        "p90": _rank(numbers, 90),
        "max": format(max(numbers), "f") if numbers else None,
        "note": NOT_REALISABLE,
    }


@dataclass
class QualitySummary:
    launches: Counter[str] = field(default_factory=Counter)
    price: Counter[str] = field(default_factory=Counter)
    liquidity: Counter[str] = field(default_factory=Counter)


def summarise_launches(items: Iterable[LaunchQuality]) -> dict[str, Any]:
    summary = QualitySummary()
    for item in items:
        summary.launches[item.mode.value] += 1
        summary.price[item.price.value] += 1
        summary.liquidity[item.liquidity.value] += 1
    return {
        "by_mode": {mode.value: summary.launches.get(mode.value, 0) for mode in LaunchMode},
        "price_quality": {q.value: summary.price.get(q.value, 0) for q in PriceQuality},
        "liquidity_quality": {q.value: summary.liquidity.get(q.value, 0) for q in LiquidityQuality},
        "rules_version": RULES_VERSION,
    }


def outcome_statistics(items: Iterable[OutcomeQuality]) -> dict[str, Any]:
    """Per window: every window counted by status, mode and price evidence;
    price-change distributions split by mode and evidence; exclusion reasons."""
    windows: dict[int, list[OutcomeQuality]] = {}
    for item in items:
        windows.setdefault(item.window_seconds, []).append(item)
    result: dict[str, Any] = {}
    for seconds in sorted(windows):
        group = windows[seconds]
        measured = [item for item in group if item.status == OutcomeStatus.MEASURED.value]
        by_mode: dict[str, Any] = {}
        for mode in LaunchMode:
            in_mode = [item for item in measured if item.mode == mode]
            by_mode[mode.value] = {
                "measured": len(in_mode),
                "sufficient_price_evidence": distribution(
                    item.price_change
                    for item in in_mode
                    if item.price_evidence == PriceEvidence.SUFFICIENT
                ),
                "insufficient_price_evidence": distribution(
                    item.price_change
                    for item in in_mode
                    if item.price_evidence != PriceEvidence.SUFFICIENT
                ),
            }
        reasons: Counter[str] = Counter(
            reason for item in group if not item.comparable for reason in item.reasons
        )
        result[str(seconds)] = {
            "windows": len(group),
            "by_status": dict(sorted(Counter(item.status for item in group).items())),
            "measured": len(measured),
            "comparable": sum(item.comparable for item in group),
            "excluded": sum(not item.comparable for item in group),
            "by_mode": by_mode,
            "exclusion_reasons": dict(sorted(reasons.items())),
        }
    return result


def ranking(
    items: Iterable[OutcomeQuality], window_seconds: int, *, limit: int = 50
) -> list[dict[str, Any]]:
    """Comparable windows only, highest observed change first (ties by launch id)."""
    eligible = [
        (number, item)
        for item in items
        if item.window_seconds == window_seconds
        and item.comparable
        and (number := _decimal(item.price_change)) is not None
    ]
    eligible.sort(key=lambda pair: (-pair[0], str(pair[1].launch_id)))
    return [{"launch_id": str(item.launch_id), **item.as_json()} for _, item in eligible[:limit]]


def samples_by_launch(
    rows: Iterable[tuple[UUID, datetime, int | None, Mapping[str, Any]]],
    convert: Any,
) -> tuple[dict[UUID, list[CurveSample]], int]:
    """Decoded curve snapshots grouped per launch; unreadable ones counted, not guessed."""
    grouped: dict[UUID, list[CurveSample]] = {}
    unreadable = 0
    for launch_id, read_at, slot, facts in rows:
        try:
            sample = convert(read_at, slot, dict(facts))
        except (KeyError, TypeError, ValueError):
            unreadable += 1
            continue
        grouped.setdefault(launch_id, []).append(sample)
    return grouped, unreadable


__all__ = [
    "DOCUMENTED_INITIAL_VIRTUAL_SOL",
    "EXECUTABLE_PRICE",
    "RULES_VERSION",
    "TOKEN_OFFSET",
    "LaunchMode",
    "LaunchQuality",
    "LiquidityQuality",
    "OutcomeQuality",
    "PriceEvidence",
    "PriceQuality",
    "ReadQuality",
    "assess_launch",
    "assess_outcome",
    "distribution",
    "liquidity_quality",
    "outcome_statistics",
    "ranking",
    "read_quality",
    "samples_by_launch",
    "summarise_launches",
]
