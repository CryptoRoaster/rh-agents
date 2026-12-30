"""The recorded arrivals once more, trade by trade, through the detector's own rules.

Everything a market showed at a moment is rebuilt from the rows that had been written by
then, in the order they were written. The result is compared with what the complete
recording yields; every difference is named. Nothing is written and no provider asked.

The times are SIMULATED: the poll and the computation follow a stated model, the arrival
of every row is its recorded stamp. They say what a detector beside this capture would
have needed, not what one did.
"""

from __future__ import annotations

import time
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.efficiency import detect
from src.solana.hub.flow import LIVE
from src.solana.signals import decide, rules, sources
from src.solana.signals.contracts import SignalCandidate, State
from src.solana.signals.marketport import Book
from src.solana.signals.measure import Hint
from src.solana.wallets import sql as t
from src.solana.wallets.exits import runner as exits
from src.solana.wallets.research import runner as research
from src.solana.wallets.research.history import WalletHistory, build, utc

BATCH: Final = 20
MAX_MINTS: Final = 2_000


@dataclass(frozen=True)
class Model:
    """What a detector would need beside the recorded stamps, in seconds. `commit` is an
    upper assumption (no commit is recorded), `compute` the slowest of the markets read
    from the running database when this was written (median 0.023)."""

    commit: float = 0.5  # from the stamp of a row until another process can read it
    poll: float = 0.5
    compute: float = 0.15  # one market: read, triggers, checks
    persist: float = 0.05


@dataclass
class Recording:
    batch: exits.Batch
    launches: Mapping[str, Any]
    hints: Sequence[Hint]
    imported: Mapping[tuple[str, int], datetime]
    recorded: Mapping[tuple[str, datetime], datetime]  # readings, when they were written
    live: Mapping[str, list[datetime]]  # import stamps of the live trades, per market
    fixtures: set[str] = field(default_factory=set)

    @property
    def mints(self) -> list[str]:
        return sorted(self.live)


async def record(
    source: async_sessionmaker[AsyncSession], since: datetime, until: datetime,
    *, fixture: bool = False,
) -> Recording:  # fmt: skip
    """The markets with live trades of the span, with all that was recorded about them."""
    tr, wl, ms = t.trades.c, t.launches, t.market_security.c
    async with source() as session:
        rows = await session.execute(
            select(tr.mint, tr.imported_at)
            .where(
                tr.source_key.like(LIVE) if not fixture else tr.is_fixture.is_(True),
                tr.imported_at >= since, tr.imported_at <= until,
                tr.is_fixture.is_(fixture),
            )
            .distinct()
        )  # fmt: skip
        live: dict[str, list[datetime]] = defaultdict(list)
        for mint, at in rows:
            live[str(mint)].append(utc(at))
        mints = sorted(live)[:MAX_MINTS]
        whole = exits.Batch(research.Batch({}, {}, {}, {}, {}), {}, {}, {}, {}, {})
        launches: dict[str, Any] = {}
        imported: dict[tuple[str, int], datetime] = {}
        recorded: dict[tuple[str, datetime], datetime] = {}
        for start in range(0, len(mints), BATCH):
            part = mints[start : start + BATCH]
            found = await exits.load(session, part)
            for name in ("trades", "wallets"):  # plain rows: they go to other processes
                getattr(whole.base, name).update(
                    {k: [dict(x) for x in v] for k, v in getattr(found.base, name).items()}
                )
            for name in ("markets", "watches", "security"):
                getattr(whole.base, name).update(getattr(found.base, name))
            for name in ("watches", "intervals", "states", "pools"):
                getattr(whole, name).update(getattr(found, name))
            for r in await session.execute(
                select(
                    wl.c.mint, wl.c.launched_at, wl.c.creator_address, wl.c.launched_at_basis,
                    wl.c.first_known_at, wl.c.updated_at,
                ).where(wl.c.mint.in_(part))
            ):  # fmt: skip
                launches[r.mint] = r
            wallets = sorted({str(x["wallet"]) for m in part for x in found.base.trades[m]})
            for n in range(0, len(wallets), 500):
                for r in await session.execute(
                    select(tr.signature, tr.event_index, tr.imported_at).where(
                        tr.wallet.in_(wallets[n : n + 500])
                    )
                ):
                    imported[str(r.signature), int(r.event_index)] = utc(r.imported_at)
            for r in await session.execute(
                select(ms.mint, ms.known_at, ms.recorded_at).where(ms.mint.in_(part))
            ):
                recorded[r.mint, utc(r.known_at)] = utc(r.recorded_at)
        hints = await sources.hints(session)
    return Recording(
        whole, launches, hints, imported, recorded,
        {m: sorted(live[m]) for m in mints}, set(mints) if fixture else set(),
    )  # fmt: skip


def _row(rec: Recording, row: Mapping[Any, Any]) -> datetime:
    return rec.imported.get((str(row["signature"]), int(row["event_index"])), utc(row["known_at"]))


class View:
    """One market as it could be read at a moment. Wallet records are kept between
    moments and built again only when a new trade of the wallet can be read."""

    def __init__(self, rec: Recording, mint: str) -> None:
        self.rec, self.mint = rec, mint
        base = rec.batch.base
        self.rows = sorted(
            ((_row(rec, r), n, r) for n, r in enumerate(base.trades.get(mint) or [])),
            key=lambda x: x[:2],
        )
        self.stamps = [x[0] for x in self.rows]
        self.wallets: dict[str, tuple[list[datetime], list[Mapping[Any, Any]]]] = {}
        self._built: dict[str, tuple[int, WalletHistory]] = {}

    def _history(self, wallet: str, moment: datetime) -> WalletHistory | None:
        if wallet not in self.wallets:
            own = sorted(
                ((_row(self.rec, r), n, r) for n, r in enumerate(self._all(wallet))),
                key=lambda x: x[:2],
            )
            self.wallets[wallet] = [x[0] for x in own], [x[2] for x in own]
        stamps, rows = self.wallets[wallet]
        count = bisect_right(stamps, moment)
        if not count:
            return None
        kept = self._built.get(wallet)
        if kept is None or kept[0] != count:
            kept = self._built[wallet] = count, build(wallet, rows[:count])
        return kept[1]

    def _all(self, wallet: str) -> Sequence[Mapping[Any, Any]]:
        return self.rec.batch.base.wallets.get(wallet) or []

    def at(self, moment: datetime | None) -> sources.Loaded:
        """Everything written by `moment`; with None the whole recording. A running watch
        had no row yet: only ended ones are seen."""
        rec, mint, base = self.rec, self.mint, self.rec.batch.base
        last = datetime.max.replace(tzinfo=self.stamps[0].tzinfo) if moment is None else moment
        rows = [x[2] for x in self.rows[: bisect_right(self.stamps, last)]]
        security = [
            s
            for s in base.security.get(mint, [])
            if rec.recorded.get((mint, s.known_at), s.known_at) <= last
        ]
        watches = [w for w in rec.batch.watches.get(mint, []) if w.end <= last]
        wallets = sorted({str(r["wallet"]) for r in rows})
        histories = {w: h for w in wallets if (h := self._history(w, last)) is not None}
        own = exits.Batch(
            research.Batch(
                {mint: rows}, {}, base.markets,
                {mint: [(w.start, w.end) for w in watches]}, {mint: security},
            ),
            {}, {mint: watches},
            {mint: [i for i in rec.batch.intervals.get(mint, []) if i.end <= last]},
            {mint: [s for s in rec.batch.states.get(mint, []) if s.known_at <= last]},
            rec.batch.pools,
        )  # fmt: skip
        hints = [h for h in rec.hints if h.seen_at <= last]
        loaded = sources.Loaded({}, {}, {}, Book("UNAVAILABLE"), {}, set())
        if rows:
            launch = rec.launches.get(mint)
            loaded.subjects[mint] = sources._subject(mint, own, histories, hints, launch)
        loaded.readings[mint] = sorted(security, key=lambda s: s.known_at)
        return loaded


@dataclass
class Found:
    """One signal of the replay with its simulated way."""

    candidate: SignalCandidate
    received_at: datetime
    imported_at: datetime
    detected_at: datetime
    persisted_at: datetime
    state: State
    checks: Mapping[str, str] = field(default_factory=dict)

    @property
    def valid_until(self) -> datetime:
        seconds = rules.VALID_SECONDS[self.candidate.strategy]
        return self.candidate.signal_at + timedelta(seconds=seconds)


@dataclass
class Result:
    found: dict[str, Found]
    reference: dict[str, SignalCandidate]
    differences: list[dict[str, str]]
    markets: int = 0
    steps: int = 0
    seconds: float = 0.0
    slowest: float = 0.0


def _judged(candidate: SignalCandidate, loaded: sources.Loaded, now: datetime) -> Any:
    found = detect.judge(candidate, loaded, max(now, candidate.available_at))
    return found[0] if found else None


def replay(rec: Recording, model: Model, *, tick: datetime) -> Result:
    """Every market in the order its trades were written. `tick` anchors the polls."""
    out = Result({}, {}, [])
    for mint in rec.mints:
        view = View(rec, mint)
        if not view.rows:
            continue
        out.markets += 1
        done: set[datetime] = set()
        known: set[str] = set()
        for stamp in rec.live[mint]:
            readable = stamp + timedelta(seconds=model.commit)
            turns = max(0, -int(-(readable - tick).total_seconds() // model.poll))
            seen = tick + timedelta(seconds=turns * model.poll)
            if seen in done:
                continue
            done.add(seen)
            began = time.perf_counter()
            loaded = view.at(seen - timedelta(seconds=model.commit))
            detected = seen + timedelta(seconds=model.compute)
            for c in detect.examine(mint, loaded, known.__contains__, detected):
                known.add(c.key)
                subject = loaded.subjects[mint]
                trade = next(x for x in subject.tape.trades if x.signature == c.trigger)
                key = (trade.signature, trade.event_index)
                if (detected - c.signal_at).total_seconds() > rules.LIVE_SECONDS:
                    continue  # older than this pass: history, not a detection
                decision = _judged(c, loaded, detected)
                out.found[c.key] = Found(
                    c, subject.known_at(trade), rec.imported.get(key, stamp), detected,
                    detected + timedelta(seconds=model.persist),
                    State.WAITING_FOR_EVIDENCE if decision is None else decision.state,
                    {} if decision is None
                    else {str(g["key"]): str(g["status"]) for g in decision.gates},
                )  # fmt: skip
            took = time.perf_counter() - began
            out.steps += 1
            out.seconds += took
            out.slowest = max(out.slowest, took)
        first, last = rec.live[mint][0], rec.live[mint][-1]
        whole = view.at(None)
        for c in detect.examine(mint, whole, lambda _: False, last):
            if c.signal_at >= first - timedelta(minutes=1) and _live(rec, c, whole, mint):
                out.reference[c.key] = c
        out.differences += _differences(rec, view, mint, out)
    return out


def parts(rec: Recording, count: int) -> list[Recording]:
    """The markets in shares of about the same work, each with all it needs."""
    order = sorted(rec.mints, key=lambda m: -len(rec.live[m]) * len(rec.batch.base.trades[m]))
    out = []
    for n in range(max(1, count)):
        own = set(order[n :: max(1, count)])
        if not own:
            continue
        base = rec.batch.base
        wallets = {str(r["wallet"]) for m in own for r in base.trades[m]}
        out.append(
            replace(
                rec,
                live={m: rec.live[m] for m in sorted(own)},
                batch=replace(
                    rec.batch,
                    base=replace(
                        base,
                        trades={m: base.trades[m] for m in own},
                        wallets={w: base.wallets[w] for w in wallets if w in base.wallets},
                    ),
                ),
            )
        )
    return out


def merge(results: Sequence[Result]) -> Result:
    out = Result({}, {}, [])
    for own in results:
        out.found.update(own.found)
        out.reference.update(own.reference)
        out.differences += own.differences
        out.markets += own.markets
        out.steps += own.steps
        out.seconds += own.seconds
        out.slowest = max(out.slowest, own.slowest)
    return out


def _live(rec: Recording, c: SignalCandidate, loaded: sources.Loaded, mint: str) -> bool:
    subject = loaded.subjects[mint]
    trade = next(x for x in subject.tape.trades if x.signature == c.trigger)
    return (subject.known_at(trade) - trade.at).total_seconds() <= rules.LIVE_SECONDS


def _differences(rec: Recording, view: View, mint: str, out: Result) -> list[dict[str, str]]:
    """Why the replay and the complete recording disagree about a signal."""
    found = {k: v.candidate for k, v in out.found.items() if v.candidate.mint == mint}
    whole = {k: v for k, v in out.reference.items() if v.mint == mint}
    late = [
        (utc(r["event_time"]), stamp)
        for stamp, _, r in view.rows
        if (stamp - utc(r["event_time"])).total_seconds() > rules.LIVE_SECONDS
    ]
    items: list[dict[str, str]] = []
    for kind, own, other in (("MISSED", whole, found), ("ONLY_LIVE", found, whole)):
        for key, c in own.items():
            if key in other:
                continue
            detected = out.found[key].detected_at if key in out.found else c.signal_at
            near = any(
                x.strategy == c.strategy and abs((x.signal_at - c.signal_at).total_seconds())
                <= decide.WINDOWS[c.strategy] + rules.D["spacing"]
                for x in other.values()
            )  # fmt: skip
            wallets = {w.address for w in c.wallets}
            if any(at <= c.signal_at and stamp > detected for at, stamp in late):
                why = "TRADES_IMPORTED_LATER"
            elif any(h.seen_at > c.signal_at and wallets & set(h.members) for h in rec.hints):
                why = "GROUP_FOUND_LATER"
            elif near:
                why = "OTHER_TRIGGER_OF_THE_SAME_CASE"
            elif c.strategy == "A":
                why = "WALLET_HISTORY_IMPORTED_LATER"
            else:
                why = "UNEXPLAINED"
            items.append({"kind": kind, "strategy": c.strategy, "key": key, "cause": why})
    return items


def summary(out: Result) -> dict[str, Any]:
    both = set(out.found) & set(out.reference)
    causes = Counter((d["kind"], d["strategy"], d["cause"]) for d in out.differences)
    return {
        "state": "SIMULATED",
        "markets": out.markets,
        "steps": out.steps,
        "found": len(out.found),
        "reference": len(out.reference),
        "matched": len(both),
        "differences": [
            {"kind": k, "strategy": s, "cause": c, "signals": n}
            for (k, s, c), n in sorted(causes.items(), key=lambda x: -x[1])
        ],
        "compute_seconds": round(out.seconds, 2),
        "compute_ms_mean": round(1_000 * out.seconds / out.steps, 1) if out.steps else None,
        "compute_ms_max": round(1_000 * out.slowest, 1),
    }


__all__ = [
    "Found",
    "Model",
    "Recording",
    "Result",
    "View",
    "merge",
    "parts",
    "record",
    "replay",
    "summary",
]
