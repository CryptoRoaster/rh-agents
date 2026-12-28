"""A transparent, versioned ranking: seven separate dimensions, no hidden total score.

Each dimension gives a level, the figure it rests on, the data it used, its
coverage, its uncertainty and what is missing. A missing dimension is
INSUFFICIENT_EVIDENCE or UNKNOWN, never a neutral middle value, and too little
data never earns a positive level.

The QUALIFIED list is ordered by one stated figure: the lower bound of the 90 %
cluster-bootstrap interval of the realized net result (conservative: a single
large win cannot carry a wallet to the top, because resampling the mints drops
it in many samples). Only wallets that meet every minimum (`MINIMUMS`) are
qualified; when none does, the list is empty and the preliminary views still
show what is there.

Thresholds and why (rules `wi-rank-v1`):

- 20 closed positions in >= 8 distinct mints: the bootstrap resamples mints, so
  fewer than 8 independent units give an interval that says little.
- >= 3 distinct close days: one busy day is one market situation.
- >= 90 % of sold tokens matched to observed buys: the realized figure then
  rests on known cost (the FIFO's own evidence rule).
- network fees known for >= 50 % of valued trades: costs after fees are
  claimed only when most fees were observed.
- positive result without the three largest results: no dependence on a few hits.
- the bootstrap p-value passes a Benjamini-Hochberg control at q = 0.10 across
  every wallet tested in the same run: many wallets are tested at once, so some
  look positive by chance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

RULES_VERSION: Final = "wi-rank-v1"
FDR_Q: Final = 0.10
MINIMUMS: Final = {
    "closed_positions": 20,
    "closed_mints": 8,
    "close_days": 3,
    "matched_sell_share": 0.9,
    "fee_coverage": 0.5,
}
PRELIMINARY_CLOSED: Final = 5
ACTIVE_HOURS: Final = 24
RECENT_DAYS: Final = 7
NEW_HOURS: Final = 24
REPRO_DELAY: Final = 30
REPRO_SIZE: Final = 100_000_000

LEVELS: Final = ("STRONG", "MODERATE", "WEAK", "NEGATIVE", "INSUFFICIENT_EVIDENCE")
RISK_LEVELS: Final = ("LOW", "MODERATE", "ELEVATED", "HIGH", "INSUFFICIENT_EVIDENCE")


def benjamini_hochberg(p_values: Mapping[str, float], q: float = FDR_Q) -> set[str]:
    """The addresses whose p-value passes a Benjamini-Hochberg control at q."""
    ordered = sorted(p_values.items(), key=lambda item: (item[1], item[0]))
    m = len(ordered)
    passed = 0
    for rank, (_, value) in enumerate(ordered, start=1):
        if value <= q * rank / m:
            passed = rank
    return {address for address, _ in ordered[:passed]}


def _f(value: Any) -> float | None:
    return None if value is None else float(value)


def _dimension(
    level: str,
    value: Any,
    basis: str,
    *,
    inputs: Mapping[str, Any],
    coverage: Any = None,
    uncertainty: Any = None,
    missing: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "level": level,
        "value": value,
        "basis": basis,
        "inputs": dict(inputs),
        "coverage": coverage,
        "uncertainty": uncertainty,
        "missing": list(missing),
    }


def dimensions(
    *,
    metrics: Mapping[str, Any],
    quality: Mapping[str, Any],
    replication: Mapping[str, Any],
    relations: Sequence[Mapping[str, Any]],
    funding_analysed: bool,
    significant: bool,
    last_trade_at: datetime | None,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    counts = metrics["counts"]
    realized = metrics["realized"]
    conc = metrics["concentration"]
    risk = metrics["risk"]
    unc = metrics["uncertainty"]
    closed = int(counts["closed"])
    net = realized["closed_net_lamports"]  # completed round trips (see metrics)
    out: dict[str, dict[str, Any]] = {}

    # PERFORMANCE
    if closed < PRELIMINARY_CLOSED or net is None:
        perf = "INSUFFICIENT_EVIDENCE"
    elif net <= 0:
        perf = "NEGATIVE"
    elif unc.get("status") == "COMPUTED" and unc["net_low_lamports"] > 0 and significant:
        perf = "STRONG"
    elif (conc.get("net_without_top1_lamports") or 0) > 0:
        perf = "MODERATE"
    else:
        perf = "WEAK"
    out["PERFORMANCE"] = _dimension(
        perf,
        {
            "closed_net_sol": realized["closed_net_sol"],
            "closed_roi": realized["closed_roi"],
            "realized_net_sol": realized["net_sol"],
        },
        "net after known fees of the closed positions (completed round trips, FIFO)",
        inputs={"closed": closed, "hit_rate": realized["hit_rate"]},
        coverage=quality.get("matched_sell_share"),
        uncertainty=unc,
        missing=["UNREALIZED_NOT_VALUED"] + (["FEW_CLOSED_POSITIONS"] if closed < 20 else []),
    )

    # CONSISTENCY
    halves = conc.get("halves_lamports")
    days, positive_days = conc["close_days"], conc["positive_close_days"]
    if closed < 10 or days < 2 or net is None:
        cons = "INSUFFICIENT_EVIDENCE"
    elif net <= 0:
        cons = "NEGATIVE"
    elif (
        halves
        and min(halves) > 0
        and (conc.get("net_without_top3_lamports") or 0) > 0
        and positive_days / days >= 0.6
        and conc["profitable_mints"] >= 5
    ):
        cons = "STRONG"
    elif halves and min(halves) > 0 and (conc.get("net_without_top1_lamports") or 0) > 0:
        cons = "MODERATE"
    else:
        cons = "WEAK"
    out["CONSISTENCY"] = _dimension(
        cons,
        {
            "net_without_top1_lamports": conc.get("net_without_top1_lamports"),
            "net_without_top3_lamports": conc.get("net_without_top3_lamports"),
        },
        "both halves of the close sequence, results without the largest wins, positive days",
        inputs={
            "halves_lamports": halves,
            "close_days": days,
            "positive_close_days": positive_days,
            "profitable_mints": conc["profitable_mints"],
        },
        missing=["SHORT_HISTORY"] if days < 7 else [],
    )

    # RISK (a high level is bad)
    if closed < PRELIMINARY_CLOSED:
        rlevel = "INSUFFICIENT_EVIDENCE"
    else:
        flags: list[str] = []
        gains = realized["gains_lamports"] or 0
        if gains and risk["max_drawdown_lamports"] > 0.5 * gains:
            flags.append("DRAWDOWN_ABOVE_HALF_OF_GAINS")
        if (
            _f(conc.get("top1_share_of_net")) is not None
            and (_f(conc["top1_share_of_net"]) or 0) > 0.5
        ):
            flags.append("LARGEST_WIN_ABOVE_HALF_OF_NET")
        if risk["longest_loss_streak"] >= 5:
            flags.append("LOSS_STREAK_5_OR_MORE")
        if metrics["missing_data"]["possibly_untradeable_open_positions"]:
            flags.append("OPEN_POSITIONS_POSSIBLY_UNTRADEABLE")
        rlevel = ("LOW", "MODERATE", "ELEVATED", "HIGH", "HIGH")[min(len(flags), 4)]
    out["RISK"] = _dimension(
        rlevel,
        {"max_drawdown_sol": risk["max_drawdown_sol"]},
        "drawdown against gains, dependence on the largest win, loss streaks, stale open lots",
        inputs={
            "max_drawdown_of_cost": risk["max_drawdown_of_cost"],
            "longest_loss_streak": risk["longest_loss_streak"],
            "top1_share_of_net": conc.get("top1_share_of_net"),
            "flags": flags if closed >= PRELIMINARY_CLOSED else [],
        },
    )

    # REPRODUCIBILITY at the reference delay and size
    delays = replication.get("delays", {})
    ref = delays.get(str(REPRO_DELAY), {})
    ref_status = ref.get("status", "REPRODUCIBILITY_UNKNOWN")
    from src.solana.wallets.analytics.replication import headline

    heads = {str(d): headline(replication, d, REPRO_SIZE) for d in (5, 15, 30, 60, 120)}
    if ref_status != "EVALUATED":
        rep = "INSUFFICIENT_EVIDENCE"
    else:
        ours = heads[str(REPRO_DELAY)]["net_lamports"] or 0
        if ours > 0:
            later = heads["60"]
            rep = (
                "STRONG"
                if later["status"] == "EVALUATED" and (later["net_lamports"] or 0) > 0
                else "MODERATE"
            )
        elif any((heads[d]["net_lamports"] or 0) > 0 for d in ("5", "15")):
            rep = "WEAK"
        else:
            rep = "NEGATIVE"
    out["REPRODUCIBILITY"] = _dimension(
        rep,
        {d: h["net_lamports"] for d, h in heads.items()},
        f"hypothetical follower with 0.1 SOL, delays 5-120 s (reference {REPRO_DELAY} s), "
        "proven curve states only",
        inputs={d: {"status": h["status"], "priced": h["priced"]} for d, h in heads.items()},
        coverage=ref.get("priced_positions"),
        missing=[] if ref_status == "EVALUATED" else ["REPRODUCIBILITY_UNKNOWN"],
    )

    # DATA_QUALITY
    matched = _f(quality.get("matched_sell_share"))
    fees = _f(quality.get("fee_coverage"))
    unsupported = int(quality.get("unsupported_movements") or 0)
    if matched is None or closed == 0:
        dq = "INSUFFICIENT_EVIDENCE"
    elif matched >= 0.95 and (fees or 0) >= 0.8 and unsupported == 0:
        dq = "STRONG"
    elif matched >= 0.9 and (fees or 0) >= 0.5:
        dq = "MODERATE"
    elif matched >= 0.7:
        dq = "WEAK"
    else:
        dq = "INSUFFICIENT_EVIDENCE"
    out["DATA_QUALITY"] = _dimension(
        dq,
        {"matched_sell_share": matched, "fee_coverage": fees},
        "sold tokens matched to observed buys, network fees observed, unsupported movements",
        inputs=dict(quality),
        missing=[g for g in quality.get("gaps", [])],
    )

    # NETWORK_RISK
    kinds = sorted({str(h["kind"]) for h in relations})
    if any(k in ("DIRECT_FUNDING", "SHARED_FUNDER", "CREATOR_SELF_TRADE") for k in kinds):
        net_level = "HIGH" if "CREATOR_SELF_TRADE" in kinds else "ELEVATED"
    elif any(k.startswith("SAME_SLOT") or k == "CREATOR_EARLY_REPEAT" for k in kinds):
        net_level = "ELEVATED"
    elif not funding_analysed:
        net_level = "UNKNOWN"
    else:
        net_level = "LOW"
    out["NETWORK_RISK"] = _dimension(
        net_level,
        kinds,
        "evidenced or statistical relations (relations module); hints, not proof",
        inputs={"hints": len(relations), "funding_analysed": funding_analysed},
        missing=[] if funding_analysed else ["FUNDING_NOT_ANALYSED"],
    )

    # ACTIVITY
    if last_trade_at is None:
        act = "UNKNOWN"
    else:
        age = now - last_trade_at
        act = (
            "ACTIVE"
            if age <= timedelta(hours=ACTIVE_HOURS)
            else "RECENT"
            if age <= timedelta(days=RECENT_DAYS)
            else "DORMANT"
        )
    out["ACTIVITY"] = _dimension(
        act,
        last_trade_at.isoformat() if last_trade_at else None,
        f"last recorded trade: ACTIVE <= {ACTIVE_HOURS} h, RECENT <= {RECENT_DAYS} d",
        inputs={"trades": counts["trades"]},
    )
    return out


def qualification(
    metrics: Mapping[str, Any], quality: Mapping[str, Any], significant: bool
) -> dict[str, Any]:
    counts = metrics["counts"]
    conc = metrics["concentration"]
    unc = metrics["uncertainty"]
    checks = {
        "closed_positions": counts["closed"] >= MINIMUMS["closed_positions"],
        "closed_mints": counts["closed_mints"] >= MINIMUMS["closed_mints"],
        "close_days": conc["close_days"] >= MINIMUMS["close_days"],
        "matched_sell_share": (_f(quality.get("matched_sell_share")) or 0)
        >= MINIMUMS["matched_sell_share"],
        "fee_coverage": (_f(quality.get("fee_coverage")) or 0) >= MINIMUMS["fee_coverage"],
        "net_without_top3_positive": (conc.get("net_without_top3_lamports") or 0) > 0,
        "interval_above_zero": unc.get("status") == "COMPUTED" and unc["net_low_lamports"] > 0,
        "multiple_testing": significant,
    }
    return {"qualified": all(checks.values()), "checks": checks, "minimums": MINIMUMS}


WATCH_STATES: Final = (
    "NEW",
    "PRELIMINARY",
    "WATCHLIST",
    "DEEP_ANALYSIS",
    "QUALIFIED",
    "VALIDATION_PENDING",
    "VALIDATED",
    "DETERIORATING",
    "INACTIVE",
    "INSUFFICIENT_DATA",
)
GOOD: Final = ("STRONG", "MODERATE")


def watch_state(
    *,
    dims: Mapping[str, Mapping[str, Any]],
    qualified: bool,
    closed: int,
    first_known_at: datetime | None,
    previous: str | None,
    in_pending_snapshot: bool,
    validated: bool,
    recent_net: int | None,
    now: datetime,
) -> tuple[str, str]:
    """The business state (separate from the technical analysis state), with why."""
    perf = dims["PERFORMANCE"]["level"]
    quality = dims["DATA_QUALITY"]["level"]
    if validated:
        return "VALIDATED", "FORWARD_VALIDATION_PASSED"
    if dims["ACTIVITY"]["level"] == "DORMANT":
        return "INACTIVE", f"NO_TRADE_{RECENT_DAYS}D"
    was_good = previous in ("WATCHLIST", "QUALIFIED", "VALIDATION_PENDING", "VALIDATED")
    if was_good and (perf in ("NEGATIVE", "WEAK") or (recent_net is not None and recent_net < 0)):
        return "DETERIORATING", f"PERFORMANCE_{perf}"
    if qualified:
        if in_pending_snapshot:
            return "VALIDATION_PENDING", "IN_SNAPSHOT_AWAITING_FORWARD_DATA"
        return "QUALIFIED", "MINIMUMS_MET"
    if perf in GOOD and quality not in GOOD:
        return "DEEP_ANALYSIS", f"DATA_QUALITY_{quality}"
    if perf in GOOD and dims["REPRODUCIBILITY"]["level"] == "INSUFFICIENT_EVIDENCE":
        return "DEEP_ANALYSIS", "REPRODUCIBILITY_UNKNOWN"
    if perf in GOOD:
        return "WATCHLIST", "PERFORMANCE_AND_DATA_QUALITY_GOOD"
    if closed >= PRELIMINARY_CLOSED and perf == "WEAK":
        return "PRELIMINARY", "POSITIVE_BUT_CONCENTRATED"
    if first_known_at is not None and now - first_known_at <= timedelta(hours=NEW_HOURS):
        return "NEW", "FIRST_SEEN_24H"
    return "INSUFFICIENT_DATA", f"PERFORMANCE_{perf}"


VIEWS: Final = {
    "all": "jede analysierte Wallet",
    "qualified": "erfüllt jedes Mindestkriterium (geordnet nach unterer Intervallgrenze)",
    "economic": "realisiertes Ergebnis positiv, auch ohne den größten Gewinn",
    "consistent": "Konsistenz stark oder mittel",
    "reproducible": "Reproduzierbarkeit stark oder mittel",
    "post_check": "positiv, Einstieg meist nach einer ersten Markt- und Sicherheitsprüfung",
    "early": "positiv, Profil „früher Launch“",
    "active": "Trade in den letzten 24 Stunden",
    "new": "erstmals gesehen in den letzten 24 Stunden",
    "risk": "Risiko hoch oder erhöht, oder Netzwerkrisiko hoch",
    "groups": "Teil eines Beziehungshinweises",
    "needs_analysis": "vielversprechend, aber zu wenig Daten",
}


def now_utc() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "FDR_Q",
    "MINIMUMS",
    "RULES_VERSION",
    "VIEWS",
    "WATCH_STATES",
    "benjamini_hochberg",
    "dimensions",
    "qualification",
    "watch_state",
]
