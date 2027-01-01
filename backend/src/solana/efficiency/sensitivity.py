"""What later knowledge would have changed: the same signals with delayed information.

The trigger and the trades of its market stay as they arrived. Everything else a check
reads (safety, watches, account states, launch and market records, groups, wallet
histories) becomes readable `lag` seconds later, as if its writer had been slower. Two
detectors are asked, and each is judged anew by the strategy's own code:

    one that does not wait    decides at the same moment and knows less
    one that waits            decides `lag` later, with the trades that came until then

No verdict is moved to another moment: the later one is a decision of its own.

No stored verdict changes. That alone proves nothing: while no signal passes every check,
no delay can take a qualification away. So the same path is run with a planted safety
reading four seconds before each decision: a method that saw nothing there would be blind.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.efficiency import detect, replay, study
from src.solana.hub.parts import share
from src.solana.signals import timing
from src.solana.signals.gates import PROGRAMS
from src.solana.wallets.exits.evidence import Evidence
from src.solana.wallets.research.tape import Security
from src.solana.wallets.watchproof import Proof

LAGS: Final = (0, 1, 2, 3, 5, 8, 10, 15, 30, 60, 120)
PLANTED: Final = 4.0  # seconds before the decision
SAMPLE: Final = 12  # signals per process that get a planted reading
GOOD: Final[dict[str, object]] = {
    "token_program": PROGRAMS[1], "top10_share_excl_curve": "0.10",
    "creator_among_top": False, "creator_held_share": "0.0",
}  # fmt: skip


@dataclass(frozen=True)
class Look:
    """What one signal came to with its information `lag` seconds later."""

    key: str
    strategy: str
    lag: int
    there: bool  # the trigger still exists
    state: str = ""
    market_class: str = ""
    checks: Mapping[str, str] | None = None
    waited: bool = False


def look(
    view: replay.View, found: replay.Found, model: replay.Model, lag: int,
    proofs: Sequence[Proof] | None = None, *, waits: bool = False,
) -> Look:  # fmt: skip
    key, mint = found.candidate.key, found.candidate.mint
    late = timedelta(seconds=lag)
    detected = found.detected_at + (late if waits else timedelta(0))
    seen = detected - timedelta(seconds=model.compute + model.commit)
    loaded = view.at(seen, late, proofs)
    own = detect.examine(mint, loaded, lambda k: k != key, detected)
    decision = detect.judge(own[0], loaded, max(detected, own[0].available_at)) if own else []
    if not decision:
        return Look(key, found.candidate.strategy, lag, False, waited=waits)
    # Who waits decides once, with what is there then; the first reading of its evidence
    # would be the decision of the one that did not.
    one = decision[-1 if waits else 0]
    return Look(
        key, found.candidate.strategy, lag, True, str(one.state),
        own[0].market.market_class,
        {str(g["key"]): str(g["status"]) for g in one.gates}, waits,
    )  # fmt: skip


def planted(rec: replay.Recording, found: replay.Found) -> replay.Recording:
    """The recording with one good reading, written `PLANTED` seconds before the trigger's
    own row was."""
    mint = found.candidate.mint
    lead = timedelta(seconds=PLANTED)
    at, stamp = found.candidate.available_at - lead, found.imported_at - lead
    base = rec.batch.base
    reading = Security(at, "PASS", (), dict(GOOD), "planted:control")
    return replace(
        rec,
        batch=replace(rec.batch, base=replace(base, security={**base.security, mint: [reading]})),
        recorded={**rec.recorded, (mint, at): max(at, stamp)},
    )


def examine(
    job: tuple[replay.Recording, Mapping[str, replay.Found], replay.Model],
) -> dict[str, list[Look]]:
    """One part of the markets: every signal at every lag, and the planted control."""
    rec, found, model = job
    by_mint: dict[str, list[replay.Found]] = defaultdict(list)
    for one in found.values():
        by_mint[one.candidate.mint].append(one)
    looks, control = list[Look](), list[Look]()
    for mint in rec.mints:
        if not by_mint.get(mint):
            continue
        view = replay.View(rec, mint)
        for one in by_mint[mint]:
            looks += [look(view, one, model, lag) for lag in LAGS]
            looks += [look(view, one, model, lag, waits=True) for lag in LAGS]
            if len(control) < SAMPLE * len(LAGS):
                with_it = replay.View(planted(rec, one), mint)
                # Decided from what was there with the trigger's row: not from the later poll.
                prompt = replace(
                    one, detected_at=one.imported_at
                    + timedelta(seconds=model.compute + model.commit),
                )  # fmt: skip
                control += [look(with_it, prompt, model, lag) for lag in LAGS]
    return {"looks": looks, "control": control}


def summary(
    looks: Sequence[Look], control: Sequence[Look], fast: Mapping[str, study.Signal],
    evidence: Callable[[str], Evidence | None], now: datetime,
) -> dict[str, Any]:  # fmt: skip
    base = {x.key: x for x in looks if x.lag == 0 and not x.waited}
    rows = []
    results: dict[tuple[str, int], dict[str, study.Priced]] = defaultdict(dict)
    counts: dict[tuple[str, int], Counter[str]] = defaultdict(Counter)
    for x in looks:
        first, signal = base[x.key], fast[x.key]
        own = counts[x.strategy, x.lag]
        before, after = first.checks or {}, x.checks or {}
        if not x.waited:
            own["signals"] += 1
            if not x.there:
                own["trigger_gone"] += 1
                continue
            own["class_changed"] += x.market_class != first.market_class
            own["checks_changed"] += before != after
            own["state_changed"] += x.state != first.state
            own["qualified"] += x.state == "PAPER_SIGNAL"
            safe = before.get("security") == "PASS"
            own["safety_pass_before"] += safe
            own["safety_pass_to_unknown"] += safe and after.get("security") != "PASS"
            continue
        if not x.there or signal.decided_at is None or signal.persisted_at is None:
            continue
        own["qualified_waiting"] += x.state == "PAPER_SIGNAL"
        late = timedelta(seconds=x.lag)
        case = study.case_of(
            replace(
                signal, decided_at=signal.decided_at + late,
                persisted_at=signal.persisted_at + late,
                seen_at=None if signal.seen_at is None else signal.seen_at + late,
            )
        )  # fmt: skip
        class_ = timing.classify(case, delay=study.PRIMARY, price_proven=True)
        own["entry_in_validity"] += class_ is timing.Class.ON_TIME
        proof = evidence(signal.mint) if signal.supported else None
        start = case.earliest_executable_at
        if proof is None or start is None or class_ is not timing.Class.ON_TIME:
            continue
        priced = study.price(proof, signal, start, study.PRIMARY, now)
        if priced.entered and not priced.order_open and not priced.exit_open:
            results[x.strategy, x.lag][x.key] = priced
    for (strategy, lag), own in sorted(counts.items()):
        priced_now, priced_then = results[strategy, lag], results[strategy, 0]
        both = sorted(
            k for k in set(priced_now) & set(priced_then)
            if priced_now[k].position and priced_then[k].position
        )  # fmt: skip

        def net(items: Mapping[str, study.Priced], keys: Sequence[str] = both) -> list[Any]:
            return [items[k].position for k in keys]

        rows.append(
            {
                "strategy": strategy, "lag": lag, **{k: own[k] for k in (
                    "signals", "trigger_gone", "class_changed", "checks_changed",
                    "state_changed", "qualified", "qualified_waiting", "safety_pass_before",
                    "safety_pass_to_unknown", "entry_in_validity")},
                "enterable": len(priced_now),
                "exit_changed": sum(
                    1 for a, b in zip(net(priced_now), net(priced_then), strict=True)
                    if a.gross != b.gross
                ),
                "same_cases": len(both),
                "mean": study.result(net(priced_now), f"lag:{strategy}:{lag}").get("mean"),
                "mean_without_lag": study.result(net(priced_then), f"lag:{strategy}:0").get("mean"),
            }
        )  # fmt: skip
    return {
        "state": "REPLAYED", "lags": list(LAGS), "rows": rows,
        "control": controlled(control),
        "note": "Kein Signal bestand alle Prüfungen: unveränderte Endzustände belegen keine "
        "Robustheit. Der gepflanzte Nachweis zeigt, dass der Weg eine Verspätung erkennt.",
    }  # fmt: skip


def controlled(control: Sequence[Look]) -> dict[str, Any]:
    """The planted reading has to count while the lag is shorter than its lead, and to be
    unknown afterwards."""
    found = {
        str(lag): share(sum(1 for x in own if (x.checks or {}).get("security") == "PASS"), len(own))
        for lag in LAGS
        if (own := [x for x in control if x.lag == lag and x.there])
    }
    right = bool(found) and all(
        (value == 1.0) if int(lag) <= PLANTED else (value == 0.0) for lag, value in found.items()
    )
    return {"lead_seconds": PLANTED, "safety_pass_share": found, "detected": right}


__all__ = ["LAGS", "Look", "controlled", "examine", "look", "planted", "summary"]
