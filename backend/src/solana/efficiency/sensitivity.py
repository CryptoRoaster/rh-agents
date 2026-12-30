"""What later knowledge would have changed: the same signals with delayed information.

The trigger and the trades of its market stay as they arrived. Everything else a check
reads (safety, watches, account states, launch and market records, groups, wallet
histories) becomes readable `lag` seconds later, as if its writer had been slower. The
entry moves by the same time.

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
from src.solana.signals import execution, rules, timing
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


def look(
    view: replay.View, found: replay.Found, model: replay.Model, lag: int,
    proofs: Sequence[Proof] | None = None,
) -> Look:  # fmt: skip
    key, mint = found.candidate.key, found.candidate.mint
    seen = found.detected_at - timedelta(seconds=model.compute + model.commit)
    loaded = view.at(seen, timedelta(seconds=lag), proofs)
    own = detect.examine(mint, loaded, lambda k: k != key, found.detected_at)
    if not own:
        return Look(key, found.candidate.strategy, lag, False)
    now = max(found.detected_at, own[0].available_at)
    decision = detect.judge(own[0], loaded, now)[:1]
    if not decision:
        return Look(key, found.candidate.strategy, lag, False)
    return Look(
        key, found.candidate.strategy, lag, True, str(decision[0].state),
        own[0].market.market_class,
        {str(g["key"]): str(g["status"]) for g in decision[0].gates},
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
    base = {x.key: x for x in looks if x.lag == 0}
    rows = []
    results: dict[tuple[str, int], dict[str, study.Priced]] = defaultdict(dict)
    counts: dict[tuple[str, int], Counter[str]] = defaultdict(Counter)
    for x in looks:
        first, signal = base[x.key], fast[x.key]
        own = counts[x.strategy, x.lag]
        own["signals"] += 1
        before, after = first.checks or {}, x.checks or {}
        if not x.there:
            own["trigger_gone"] += 1
        else:
            own["class_changed"] += x.market_class != first.market_class
            own["checks_changed"] += before != after
            own["state_changed"] += x.state != first.state
            own["qualified"] += x.state == "PAPER_SIGNAL"
            safe = before.get("security") == "PASS"
            own["safety_pass_before"] += safe
            own["safety_pass_to_unknown"] += safe and after.get("security") != "PASS"
        case = study.case_of(signal)
        stored = case.persisted_at
        if stored is None:
            continue
        # The information came later, so did the decision: the entry with it.
        late = replace(
            case, persisted_at=stored + timedelta(seconds=x.lag),
            decided_at=(case.decided_at or stored) + timedelta(seconds=x.lag),
        )  # fmt: skip
        class_ = timing.classify(late, delay=study.PRIMARY, price_proven=True)
        own["entry_in_validity"] += class_ is timing.Class.ON_TIME
        proof = evidence(signal.mint) if signal.supported else None
        start = late.earliest_executable_at
        if proof is None or start is None or class_ is not timing.Class.ON_TIME:
            continue
        priced = study.price(proof, signal, start, study.PRIMARY, now)
        if priced.status in (execution.PROVEN, execution.UNRESOLVED):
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
                    "state_changed", "qualified", "safety_pass_before", "safety_pass_to_unknown",
                    "entry_in_validity")},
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


# ------------------------------------------------------------------- stored decisions


def audit(
    signals: Sequence[study.Signal], rec: replay.Recording
) -> dict[str, Any]:  # fmt: skip
    """What the stored decisions counted as known though its row was written later. By
    source; the decisions stay as they are."""
    out: dict[str, Counter[str]] = defaultdict(Counter)
    whole: dict[str, Any] = {}
    for s in signals:
        if s.mint not in rec.live:
            continue
        for name in ("market", "safety", "watch", "launch"):
            out[name]["signals"] += 1
        if s.market_at is not None:
            out["market"]["used"] += 1
            out["market"]["later"] += s.market_done is not None and s.market_done > s.received_at
            out["market"]["unknown"] += s.market_done is None
        readings = [r for r in rec.batch.base.security.get(s.mint, [])
                    if r.known_at <= s.received_at]  # fmt: skip
        if readings:
            newest = max(readings, key=lambda r: r.known_at)
            out["safety"]["used"] += 1
            stamp = rec.recorded.get((s.mint, newest.known_at))
            out["safety"]["later"] += stamp is not None and stamp > s.received_at
            out["safety"]["unknown"] += stamp is None
        rows = [w for w in rec.batch.watches.get(s.mint, []) if w.start <= s.signal_at]
        if rows and s.strategy in ("D", "E"):
            # The hours and steps count a watched stretch without a trade as inactive.
            out["watch"]["used"] += 1
            stamps = {w.start: rec.written.get(("watch", s.mint, w.start), w.end) for w in rows}
            late = [w for w in rows if stamps[w.start] > s.received_at]
            out["watch"]["later"] += bool(late)
            if late:
                if s.mint not in whole:
                    whole[s.mint] = replay.View(rec, s.mint).at(None).subjects.get(s.mint)
                out["watch"]["changed"] += _tally_changed(whole[s.mint], s, late)
        launch = rec.launches.get(s.mint)
        if launch is not None and launch.creator_address:
            out["launch"]["used"] += 1
            out["launch"]["later"] += replay.utc(launch.updated_at) > s.received_at
    return {
        "state": "MEASURED",
        "sources": {
            "market": "mi_score_history: Ende des Laufs nach dem Empfang",
            "safety": "wi_market_security: geschrieben nach dem Empfang",
            "watch": "wi_market_watches: geschrieben nach dem Empfang, gelesen von hours/steps",
            "launch": "wi_launches: letzte Änderung nach dem Empfang",
        },
        "rows": {
            k: {n: v[n] for n in ("signals", "used", "later", "unknown", "changed")}
            for k, v in sorted(out.items())
        },
    }


def _tally_changed(subject: Any, s: study.Signal, late: Sequence[Any]) -> bool:
    """Whether the hours or steps of a signal come out differently without rows that were
    not there yet."""
    if subject is None:
        return False
    starts = {w.start for w in late}

    def both() -> tuple[Any, Any]:
        return (
            subject.tally(s.signal_at, rules.HOUR, 24, s.received_at),
            subject.tally(s.signal_at, rules.STEP, 12, s.received_at),
        )

    full, kept = both(), subject.evidence.watches
    subject.evidence.watches = [w for w in kept if w.start not in starts]
    try:
        return full != both()
    finally:
        subject.evidence.watches = kept


__all__ = ["LAGS", "Look", "audit", "controlled", "examine", "look", "planted", "summary"]
