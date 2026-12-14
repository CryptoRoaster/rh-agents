"""Historical strategy validation (`strategy-hypotheses-v1`): hypotheses, not a strategy.

Which signals known at a decision instant precede a relevant curve move, which
mislead, which pairs say more, in which market phase, and what is missing for
an economic evaluation. Analytical only: no order, fill or trade intent, no
model call, no network; nothing here is or claims a realisable result.

- **No look-ahead.** Signals and phase come only from
  `Index(bundle).view(launch, at, STRICT)`. Outcomes are read afterwards, only
  windows whose end read cannot precede the instant (`due_at - END_READ_EARLY >
  decision_at`, asserted per use) and only with `quality.comparable is True`.
  The forward move runs from the newest curve state known at the instant to the
  window's end read, so a move already known is never counted as a later one.
- **Fixed a priori.** Offsets, windows, thresholds, bands, the primary cell and
  the minimum sample are constants; none was fitted to an outcome. A signal
  whose evidence is missing is UNKNOWN, never zero or false.
- **Temporal hold-out.** Ranked on the development bundles only; the hold-out
  reports the same keys and never adds, removes or re-orders one.
- **Variants apart.** Mayhem curves adjust their reserves, so their price path
  is not a trading path: never ranked, never valued.
- **Economics** only on STANDARD curves with comparable outcomes: constant-
  product entry of `ENTRY_SOL` on the decision state, exit on the end state,
  fees as an ASSUMPTION grid. HYPOTHETICAL_NOT_EXECUTABLE, no profitability claim.
"""

import argparse
import math
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from itertools import combinations
from pathlib import Path
from statistics import median, quantiles
from typing import Any, Final

from src.offline import evidence, flowscore, market, protected, store
from src.offline.boundary import network_locked
from src.offline.contract import Bundle, BundleRefused, Launch, Outcome, load
from src.offline.pointintime import CaseView, Index, KnowledgeMode

STUDY: Final = "strategy-hypotheses-v1"
OFFSETS: Final = (60, 120, 300)  # decision instants, seconds after first detection
WINDOWS: Final = (300, 900, 1800)  # outcome windows, seconds after first detection
PRIMARY: Final = (120, 900)  # the one cell hypotheses are ranked in
UP_MOVE: Final = Decimal("0.25")
DOWN_MOVE: Final = Decimal("-0.50")
TARGETS: Final = ("UP", "DOWN")
MIN_SAMPLE: Final = 20
Z95: Final = 1.959964
# Restated from src.solana.outcomes.SNAPSHOT_EARLY (pinned by a test).
END_READ_EARLY: Final = timedelta(seconds=15)
INFLOW_HIGH: Final = Decimal("1")  # SOL beyond the creator's initial buy
INFLOW_SOME: Final = Decimal("0.1")
TOP10_CONCENTRATED: Final = Decimal("0.25")  # top-10 share of supply outside the curve
PATH_MOVE: Final = Decimal("0.10")  # flowscore.PRICE_MOVE
PATH_FADE: Final = Decimal("0.80")  # newest state at or below 80 % of the known high
ENTRY_SOL: Final = Decimal("0.1")
FEE_LEVELS: Final = (Decimal("0"), Decimal("0.01"), Decimal("0.02"))  # per side, ASSUMPTION
EXIT_STATE_TOLERANCE: Final = Decimal("0.001")
TOP: Final = 10
TOP_PAIRS: Final = 15
UNKNOWN: Final = "UNKNOWN"
LABEL: Final = "HYPOTHETICAL_NOT_EXECUTABLE"
LAMPORTS: Final = market.LAMPORTS_PER_SOL
# Signal name -> flowscore component (its coverage rules decide UNKNOWN).
FLOW: Final = {
    "buyers": "participation",
    "buy_share": "buy_pressure",
    "net_flow": "net_flow",
    "activity": "activity",
    "creator": "creator",
}
SIGNALS: Final = ("early_inflow", *FLOW, "price_move", "top10", "top10_trend", "flow_coverage")
# signal:band:direction it was expected to precede, stated before any outcome was read.
EXPECTED: Final = {
    (signal, band): target
    for signal, band, target in (
        item.split(":")
        for item in (
            "early_inflow:HIGH:UP buyers:BROAD:UP buy_share:POSITIVE:UP buy_share:NEGATIVE:DOWN "
            "net_flow:POSITIVE:UP net_flow:NEGATIVE:DOWN activity:ACCELERATING:UP "
            "activity:DECELERATING:DOWN price_move:UP:UP price_move:DOWN:DOWN "
            "creator:CREATOR_SOLD:DOWN top10:CONCENTRATED:DOWN top10_trend:RISING:DOWN"
        ).split()
    )
}
ECONOMICS_MISSING: Final = (
    "EXECUTABLE_QUOTES (only the curve's own reserves were read)",
    "LATENCY (entry assumed exactly on the decision-instant state)",
    "FEES (not recorded; only the ASSUMPTION grid)",
    "EXIT_LIQUIDITY_BEYOND_THE_CURVE (completion, migration, other venues)",
    "OUTCOME_EXTREMES_BETWEEN_SAMPLES (point samples; the path between is unknown)",
    "OTHER_TRADERS_REACTION_TO_OWN_ENTRY (their net quote flow is taken as unchanged)",
    "USD_VALUE (no SOL/USD rate recorded)",
)
MISSING_DATA: Final = (
    "Executable quotes at the decision instant (only curve reserves were read).",
    "Fees per trade (protocol, creator, priority): not recorded.",
    "Own latency and the state at execution time.",
    "Trade capture for unfollowed launches: flow signals stay UNKNOWN for most launches.",
    "Holder reads for unfollowed launches: concentration stays UNKNOWN for most launches.",
    "The path between outcome samples: extremes unknown, exit rules untestable.",
    "Exit liquidity after completion or migration (CURVE_CLOSED windows).",
    "Quality assessment of older windows (UNASSESSED in LIVE02/03).",
    "The Mayhem reserve rule: adjusted paths cannot be valued.",
    "SOL/USD at the instant: no USD figure is possible.",
    "The curve path of unfollowed launches: one read at detection, so their phase is "
    "SINGLE_STATE and price_move UNKNOWN.",
)
SELECTION_BIAS: Final = (
    "Only launches the discovery stream observed (one provider stream, its gaps).",
    "Trades were recorded only for followed launches: a launch without recorded trades is "
    "a launch without trade evidence (UNKNOWN), never a launch without trades.",
    "Holder reads exist only for followed launches, on a schedule.",
    "Only quality-assessed comparable windows count: launches that closed, migrated or "
    "were not re-read drop out (survivorship).",
    "Mayhem curves are excluded from ranking and economics: their path is adjusted.",
)


class StudyRefused(ValueError):
    """Inputs that cannot be studied as asked."""


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _q(value: Decimal | float | None) -> str | None:
    return None if value is None else str(Decimal(str(value)).quantize(Decimal("0.0001")))


@dataclass(frozen=True)
class Case:
    """What was known about one launch at one decision instant (STRICT view only)."""

    launch_id: str
    offset: int
    decision_at: datetime
    variant: str
    phase: str
    signals: dict[str, str]
    state: tuple[Decimal, Decimal] | None  # virtual quote (lamports), virtual token (raw)
    virtual_offset: Decimal | None  # virtual minus real quote reserves, newest read


@dataclass(frozen=True)
class Unit:
    case: Case
    window: int
    excluded: str | None
    change: Decimal | None = None
    end_price: Decimal | None = None
    end_real_quote: Decimal | None = None

    def hit(self, target: str) -> bool:
        assert self.change is not None
        return self.change >= UP_MOVE if target == "UP" else self.change <= DOWN_MOVE


def _inflow(view: CaseView) -> str:
    """SOL into the curve beyond the creator's initial buy (claim vs our newest read)."""
    claim = view.latest("NEW_TOKEN_CLAIM")
    initial = None if claim is None else _decimal(claim.facts.get("sol_amount"))
    reals = [
        real
        for item in view.all("CURVE_READ")
        if item.status == "DECODED"
        and (real := _decimal(item.facts.get("real_quote_reserves"))) is not None
    ]
    if initial is None or not reals:
        return UNKNOWN
    beyond = reals[-1] / LAMPORTS - initial
    return "HIGH" if beyond >= INFLOW_HIGH else "SOME" if beyond >= INFLOW_SOME else "LOW"


def _path(view: CaseView, variant: str) -> tuple[str, str]:
    """(phase, price_move) from the known curve states; a re-read unchanged state is QUIET."""
    if variant == market.VARIANT_MAYHEM:
        return "ADJUSTED_PATH", UNKNOWN
    states = market.points(view)
    if not states:
        return "NO_STATE", UNKNOWN
    if len(states) == 1:
        confirmed = states[0].seen_known_at > states[0].known_at
        return ("QUIET", "FLAT") if confirmed else ("SINGLE_STATE", UNKNOWN)
    last = states[-1].price
    change = last / states[0].price - 1
    move = "UP" if change >= PATH_MOVE else "DOWN" if change <= -PATH_MOVE else "FLAT"
    if last / max(p.price for p in states) <= PATH_FADE:
        return "FADING", move
    return ("RISING" if change >= PATH_MOVE else "QUIET"), move


def read_case(index: Index, launch: Launch, offset: int) -> Case:
    at = launch.first_detected_at + timedelta(seconds=offset)
    view = index.view(launch, at, KnowledgeMode.STRICT)
    assert all(item.known_at <= at for item in view.observations)
    variant = str(market.curve_variant(view)["variant"])
    creator = None if view.creator is None else view.creator.address
    parts = flowscore.assess(view, creator=creator)["components"]
    found = {
        name: str(parts[part]["band"]) if parts[part]["status"] == "SCORED" else UNKNOWN
        for name, part in FLOW.items()
    }
    phase, found["price_move"] = _path(view, variant)
    holders = [item for item in view.all("HOLDER_READ") if item.status == "DECODED"]
    share = None if not holders else _decimal(holders[-1].facts.get("top10_share_excl_curve"))
    found["top10"] = (
        UNKNOWN if share is None else "CONCENTRATED" if share >= TOP10_CONCENTRATED else "DISPERSED"
    )
    found["top10_trend"] = str(evidence.holder_series(view).get("top10_direction") or UNKNOWN)
    found["early_inflow"] = _inflow(view)
    found["flow_coverage"] = str(market.coverage(view)["status"])
    states = market.points(view)
    reads = [
        (vq, real)
        for item in view.all("CURVE_READ")
        if item.status == "DECODED"
        and (vq := _decimal(item.facts.get("virtual_quote_reserves"))) is not None
        and (real := _decimal(item.facts.get("real_quote_reserves"))) is not None
    ]
    return Case(
        launch_id=launch.launch_id,
        offset=offset,
        decision_at=at,
        variant=variant,
        phase=phase,
        signals={name: found[name] for name in SIGNALS},
        state=None if not states else (states[-1].virtual_quote, states[-1].virtual_token),
        virtual_offset=None if not reads else reads[-1][0] - reads[-1][1],
    )


def forward(case: Case, window: int, outcome: Outcome | None) -> Unit:
    """The later move from the decision state, or why there is none."""
    if outcome is None:
        return Unit(case, window, "NO_WINDOW")
    if outcome.due_at - END_READ_EARLY <= case.decision_at:
        return Unit(case, window, "ELAPSED_BEFORE_DECISION")
    if outcome.status != "MEASURED":
        return Unit(case, window, f"STATUS_{outcome.status}")
    if outcome.quality is None:
        return Unit(case, window, "UNASSESSED")
    if outcome.quality.get("comparable") is not True:
        return Unit(case, window, "NOT_COMPARABLE")
    measured = outcome.measurement or {}
    end = _decimal(measured.get("end_price"))
    if end is None or end <= 0:
        return Unit(case, window, "NO_END_PRICE")
    if case.state is None:
        return Unit(case, window, "NO_DECISION_STATE")
    # Every outcome use lies strictly after the instant its signals were read at.
    assert outcome.due_at - END_READ_EARLY > case.decision_at
    change = end / (case.state[0] / case.state[1]) - 1
    return Unit(case, window, None, change, end, _decimal(measured.get("liquidity_end_quote_raw")))


def units(bundles: Sequence[Bundle]) -> list[Unit]:
    found: list[Unit] = []
    for bundle in bundles:
        index = Index(bundle)
        outcomes = {(item.launch_id, item.window_seconds): item for item in bundle.outcomes}
        for launch in sorted(bundle.launches, key=lambda x: (x.first_detected_at, x.launch_id)):
            if launch.is_fixture:
                continue
            for offset in OFFSETS:
                case = read_case(index, launch, offset)
                for window in WINDOWS:
                    found.append(forward(case, window, outcomes.get((launch.launch_id, window))))
    return found


def wilson(hits: int, n: int) -> tuple[float, float] | None:
    if n == 0:
        return None
    p, z2 = hits / n, Z95 * Z95
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return max(0.0, centre - half), min(1.0, centre + half)


Pairs = tuple[tuple[str, str], ...]


def _eligible(found: Sequence[Unit], offset: int, window: int, variant: str) -> list[Unit]:
    return [
        u
        for u in found
        if u.excluded is None
        and (u.case.offset, u.window, u.case.variant) == (offset, window, variant)
    ]


def _holds(unit: Unit, pairs: Pairs) -> bool:
    return all(unit.case.signals[signal] == value for signal, value in pairs)


def measure(cell: Sequence[Unit], pairs: Pairs, target: str) -> dict[str, Any]:
    """Hit rate of `target` where every (signal, value) holds, against the cell's base rate."""
    members = [u for u in cell if _holds(u, pairs)]
    n, hits = len(members), sum(u.hit(target) for u in members)
    base = sum(u.hit(target) for u in cell) / len(cell) if cell else None
    rate = hits / n if n else None
    ci = wilson(hits, n)
    lift = None if rate is None or not base else rate / base
    if n < MIN_SAMPLE or ci is None:
        status = "INSUFFICIENT_SAMPLE"
    elif not base:
        status = "NO_BASE_EVENTS"
    elif ci[0] > base:
        status = "INFORMATIVE"
    elif lift is not None and lift < 1 and ci[1] < base:
        status = "MISLEADING"
    else:
        status = "INCONCLUSIVE"
    expected = sorted({EXPECTED[pair] for pair in pairs if pair in EXPECTED})
    return {
        "n": n,
        "hits": hits,
        "hit_rate": _q(rate),
        "base_n": len(cell),
        "base_rate": _q(base),
        "lift": _q(lift),
        "wilson95": None if ci is None else [_q(ci[0]), _q(ci[1])],
        "status": status,
        "expected_a_priori": expected,
        "contradicts_expectation": target in expected and status == "MISLEADING",
    }


def _key(offset: int, window: int, target: str, pairs: Pairs) -> str:
    return f"{offset}s|{window}s|{target}|" + "&".join(f"{s}={v}" for s, v in pairs)


def singles(found: Sequence[Unit]) -> dict[str, dict[str, Any]]:
    """Every single signal value (UNKNOWN included, never ranked) in every STANDARD cell."""
    table: dict[str, dict[str, Any]] = {}
    for offset in OFFSETS:
        for window in WINDOWS:
            cell = _eligible(found, offset, window, market.VARIANT_STANDARD)
            for target in TARGETS:
                for signal in SIGNALS:
                    for value in sorted({u.case.signals[signal] for u in cell}):
                        pairs = ((signal, value),)
                        table[_key(offset, window, target, pairs)] = measure(cell, pairs, target)
    return table


def ranked(dev: Sequence[Unit], hold: Sequence[Unit], width: int, limit: int) -> dict[str, Any]:
    """Rank in the development primary cell only; the hold-out reports the same keys.

    Candidates are the known signal-value sets present in the development cell;
    no outcome chooses them and the hold-out never adds or removes one.
    """
    dev_cell = _eligible(dev, *PRIMARY, market.VARIANT_STANDARD)
    hold_cell = _eligible(hold, *PRIMARY, market.VARIANT_STANDARD)
    found: set[Pairs] = set()
    for u in dev_cell:
        for names in combinations(SIGNALS, width):
            pairs = tuple((s, u.case.signals[s]) for s in names)
            if all(value != UNKNOWN for _, value in pairs):
                found.add(pairs)
    out: dict[str, Any] = {"width": width, "candidates": len(found), "top": {}, "misleading": {}}
    for target in TARGETS:
        rows = [(p, measure(dev_cell, p, target)) for p in sorted(found)]
        usable = [(p, r) for p, r in rows if r["n"] >= MIN_SAMPLE and r["lift"] is not None]
        usable.sort(key=lambda item: (-Decimal(item[1]["lift"]), -item[1]["n"], item[0]))

        def both(pairs: Pairs, row: dict[str, Any], target: str = target) -> dict[str, Any]:
            key = _key(*PRIMARY, target, pairs)
            return {"key": key, "development": row, "holdout": measure(hold_cell, pairs, target)}

        out["top"][target] = [both(p, r) for p, r in usable if Decimal(r["lift"]) > 1][:limit]
        out["misleading"][target] = [both(p, r) for p, r in usable if r["status"] == "MISLEADING"]
    return out


def phases(found: Sequence[Unit]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for variant in sorted({u.case.variant for u in found}):
        for offset in OFFSETS:
            for window in WINDOWS:
                cell = _eligible(found, offset, window, variant)
                rows: dict[str, Any] = {}
                for name in sorted({u.case.phase for u in cell}):
                    group = [u for u in cell if u.case.phase == name]
                    rows[name] = {
                        "n": len(group),
                        "up_rate": _q(sum(u.hit("UP") for u in group) / len(group)),
                        "down_rate": _q(sum(u.hit("DOWN") for u in group) / len(group)),
                        "median_forward_change": _q(median(u.change or Decimal(0) for u in group)),
                        "status": "INSUFFICIENT_SAMPLE" if len(group) < MIN_SAMPLE else "REPORTED",
                    }
                if rows:
                    out[f"{variant}|{offset}s|{window}s"] = rows
    return out


def exit_state(unit: Unit) -> str | None:
    """Why the end state cannot be valued on the constant product, if it cannot."""
    if unit.case.variant != market.VARIANT_STANDARD or unit.excluded is not None:
        return "NOT_A_TRADING_PATH"
    if unit.case.state is None or unit.end_price is None:
        return "NO_REFERENCE_STATE"
    if unit.case.virtual_offset is None or unit.end_real_quote is None:
        return "EXIT_STATE_UNVERIFIED"
    with localcontext() as context:
        context.prec = 50
        k = unit.case.state[0] * unit.case.state[1]
        end_quote = (k * unit.end_price).sqrt()
        implied_real = end_quote - unit.case.virtual_offset
        if abs(implied_real - unit.end_real_quote) > EXIT_STATE_TOLERANCE * end_quote:
            return "EXIT_STATE_OFF_THE_CONSTANT_PRODUCT"
    return None


def round_trip(unit: Unit, fee: Decimal) -> Decimal:
    """Return on ENTRY_SOL: buy on the decision state, sell on the end state.

    The end state is the observed one plus our own quote (others' net quote flow
    taken as unchanged), on the decision state's constant product; price impact
    is charged on both legs from the reserves, `fee` on each side (ASSUMPTION).
    """
    assert exit_state(unit) is None and unit.case.state is not None and unit.end_price
    with localcontext() as context:
        context.prec = 50
        vq, vt = unit.case.state
        k = vq * vt
        paid = ENTRY_SOL * LAMPORTS
        into = paid * (1 - fee)
        tokens = vt - k / (vq + into)
        quote_end = (k * unit.end_price).sqrt() + into
        received = quote_end - k / (k / quote_end + tokens)
        return +(received * (1 - fee) / paid - 1)


def economics(found: Sequence[Unit], keys: Sequence[str]) -> dict[str, Any]:
    cells: dict[str, Any] = {}
    for offset in OFFSETS:
        for window in WINDOWS:
            cell = _eligible(found, offset, window, market.VARIANT_STANDARD)
            groups = {"ALL": cell}
            if (offset, window) == PRIMARY:
                for key in keys:  # "signal=value&...": the entry condition, target-free
                    pairs = tuple((s, v) for s, v in (p.split("=", 1) for p in key.split("&")))
                    groups[f"WHEN:{key}"] = [u for u in cell if _holds(u, pairs)]
            for name, group in groups.items():
                skipped = Counter(r for u in group if (r := exit_state(u)) is not None)
                valued = [u for u in group if exit_state(u) is None]
                by_fee: dict[str, Any] = {}
                for fee in FEE_LEVELS:
                    values = sorted(round_trip(u, fee) for u in valued)
                    by_fee[f"fee_{fee}_per_side"] = {
                        "n": len(values),
                        "median": _q(median(values)) if values else None,
                        "quartiles": [_q(v) for v in quantiles(values, n=4)[::2]]
                        if len(values) >= 4
                        else None,
                        "range": [_q(values[0]), _q(values[-1])] if values else None,
                    }
                cells[f"{offset}s|{window}s|{name}"] = {
                    "skipped": dict(sorted(skipped.items())),
                    "by_assumed_fee": by_fee,
                }
    return {
        "label": LABEL,
        "profitability_claim": "NONE",
        "entry_size_sol": str(ENTRY_SOL),
        "model": "constant product: entry on the decision-instant state, exit on the window's "
        "end state plus the own entry quote, price impact on both legs",
        "fees": {"basis": "ASSUMPTION", "levels_per_side": [str(f) for f in FEE_LEVELS]},
        "scope": "STANDARD curves with comparable outcomes; MAYHEM_MODE and UNKNOWN never",
        "missing": list(ECONOMICS_MISSING),
        "cells": cells,
    }


def report(found: Sequence[Unit], keys: Sequence[str]) -> dict[str, Any]:
    last = {u.case.launch_id: u.case for u in found if u.case.offset == OFFSETS[-1]}
    unknown: dict[str, Any] = {}
    for offset in OFFSETS:
        cases = [u.case for u in found if u.case.offset == offset and u.window == WINDOWS[0]]
        unknown[f"{offset}s"] = {
            s: _q(sum(c.signals[s] == UNKNOWN for c in cases) / len(cases)) if cases else None
            for s in SIGNALS
        }
    return {
        "launches": len(last),
        "variants": dict(sorted(Counter(c.variant for c in last.values()).items())),
        "followed_by_last_offset": sum(
            c.signals["flow_coverage"] != market.FLOW_NOT_CAPTURED for c in last.values()
        ),
        "units_by_exclusion": {
            variant: dict(
                sorted(
                    Counter(
                        u.excluded or "ELIGIBLE" for u in found if u.case.variant == variant
                    ).items()
                )
            )
            for variant in sorted({u.case.variant for u in found})
        },
        "signal_unknown_share": unknown,
        "hypotheses": singles(found),
        "phases": phases(found),
        "economics": economics(found, keys),
    }


def study(dev: Sequence[Bundle], holdout: Bundle) -> dict[str, Any]:
    dev_ids = {launch.launch_id for bundle in dev for launch in bundle.launches}
    if dev_ids & {launch.launch_id for launch in holdout.launches}:
        raise StudyRefused("A launch appears in both development and hold-out")
    dev_units, hold_units = units(dev), units([holdout])
    single = ranked(dev_units, hold_units, 1, TOP)
    # The development's top three per target, as entry conditions (never the hold-out's).
    keys = sorted(
        {row["key"].split("|")[3] for target in TARGETS for row in single["top"][target][:3]}
    )
    return {
        "study": STUDY,
        "label": LABEL,
        "profitability_claim": "NONE",
        "knowledge_mode": KnowledgeMode.STRICT.value,
        "inputs": {
            "development": [b.content_sha256[:12] for b in dev],
            "holdout": holdout.content_sha256[:12],
            "runs": {
                "development": sorted(r.label for b in dev for r in b.runs),
                "holdout": sorted(r.label for r in holdout.runs),
            },
        },
        "fixed_a_priori": {
            "offsets_seconds": list(OFFSETS),
            "windows_seconds": list(WINDOWS),
            "primary_cell_seconds": list(PRIMARY),
            "moves": {"UP": str(UP_MOVE), "DOWN": str(DOWN_MOVE)},
            "min_sample": MIN_SAMPLE,
            "end_read_early_seconds": END_READ_EARLY.total_seconds(),
            "early_inflow_sol": [str(INFLOW_SOME), str(INFLOW_HIGH)],
            "top10_concentrated": str(TOP10_CONCENTRATED),
            "path": {"move": str(PATH_MOVE), "fade": str(PATH_FADE)},
            "flow_rules": flowscore.RULES_VERSION,
            "expected_direction": {f"{s}={v}": t for (s, v), t in sorted(EXPECTED.items())},
        },
        "method": {
            "forward_move": "window end_price / price of the newest curve state known at the "
            "instant - 1 (LAMPORTS_PER_RAW_TOKEN curve samples, not results)",
            "statistics": "hit rate vs the cell's base rate, lift, Wilson 95 %; INFORMATIVE "
            "when the interval lies above the base rate, MISLEADING below it with lift < 1",
            "ranking": "development primary cell only, by lift (n >= min_sample); the hold-out "
            "reports the same keys and is never ranked",
            "multiple_comparisons": "many keys are tested: an INFORMATIVE row is a hypothesis "
            "for the next run, not a finding",
        },
        "selection_bias": list(SELECTION_BIAS),
        "ranking_single": single,
        "ranking_pairs": ranked(dev_units, hold_units, 2, TOP_PAIRS),
        "development": report(dev_units, keys),
        "holdout": report(hold_units, keys),
        "missing_data": list(MISSING_DATA),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Historical strategy hypotheses (offline)")
    parser.add_argument("--dev", nargs="+", required=True, help="development bundles")
    parser.add_argument("--holdout", required=True, help="the temporal hold-out bundle")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            result = study([load(Path(p)) for p in args.dev], load(Path(args.holdout)))
            path = protected.write(Path(args.out), "strategy", result)
    except (BundleRefused, store.StoreRefused, StudyRefused, protected.OutputRefused) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
