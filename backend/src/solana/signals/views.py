"""What the pages read. Only SELECTs, only the signal store, always bounded.

Nothing is computed over all signals here: lists come from the projection,
evaluations from what the run stored. A scenario prices stored cases again under
other assumptions and writes nothing, so it cannot change a signal.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import (
    agents,
    evaluation,
    execution,
    expectancy,
    gates,
    lifecycle,
    operate,
    persistence,
    rejections,
    rules,
    runner,
    service,
    storing,
    timing,
)
from src.solana.signals import sql as s
from src.solana.signals.contracts import State, plain
from src.solana.wallets.research import stats
from src.solana.wallets.research.history import utc

RADAR: Final = 40
CARDS: Final = 25
PAGE: Final = 50
MAX_SCENARIO: Final = 2_000
MAX_CUSTOM: Final = 5_000
STALE_AFTER: Final = timedelta(minutes=10)

PRIORITIES: Final = {"HIGH": (60.0, 101.0), "MEDIUM": (30.0, 60.0), "LOW": (0.0, 30.0)}
STATE_NAMES: Final[dict[str, str]] = {
    State.OBSERVED: "Beobachtet",
    State.UNDER_REVIEW: "In Prüfung",
    State.WAITING_FOR_EVIDENCE: "Wartet auf Belege",
    State.REJECTED: "Abgelehnt",
    State.EXPIRED: "Abgelaufen",
    State.PAPER_SIGNAL: "Paper-Signal",
    State.PAPER_OPEN: "Paper offen",
    State.PAPER_CLOSED: "Paper beendet",
    State.UNRESOLVED: "Ausstieg ungeklärt",
    State.INVALIDATED: "Ungültig geworden",
}
SECURITY_ORDER: Final = ("PASS", "STALE", "INCOMPLETE", "UNKNOWN", "REJECTED")
SORTS: Final[dict[str, Any]] = {
    "signal_at": s.current.c.signal_at,
    "priority": s.current.c.priority,
    "score": s.current.c.score,
    "groups": s.current.c.groups,
    "expected": s.current.c.expected,
    "expected_low": s.current.c.expected_low,
    "valid_until": s.current.c.valid_until,
    "symbol": s.current.c.symbol,
    "strategy": s.current.c.strategy,
    # In the order a signal passes through them, not of their English codes.
    "state": case({str(x): i for i, x in enumerate(STATE_NAMES)}, value=s.current.c.state),
    "security": case(
        {str(x): i for i, x in enumerate(SECURITY_ORDER)}, value=s.current.c.security, else_=9
    ),
}
COLUMN_NAMES: Final[dict[str, str]] = {
    "WATCH": "Beobachtung",
    "REVIEW": "In Prüfung",
    "SIGNAL": "Paper-Signal",
    "OPEN": "Offen",
    "CLOSED": "Beendet",
    "REJECTED": "Abgelehnt",
}
COSTS: Final[dict[str, str]] = {
    "none": "vor Kosten",
    "standard": "Standardkosten",
    "stress": "erhöhte Kosten",
    "adverse": "ungünstige Ausführung",
}


class NotAvailable(RuntimeError):
    """The store is missing, of another version or not configured."""


@dataclass(frozen=True)
class Filter:
    query: str | None = None
    strategy: Sequence[str] = ()
    column: str | None = None
    state: str | None = None
    market_class: str | None = None
    phase: str | None = None
    priority: str | None = None
    security: str | None = None
    quality: str | None = None
    sample: str | None = None
    stage: str | None = None  # the validation level of the strategy
    reason: str | None = None
    rejection: str | None = None
    wallet: str | None = None
    mints: Sequence[str] = ()
    since: datetime | None = None
    until: datetime | None = None

    def conditions(self) -> list[Any]:
        c = s.current.c
        out: list[Any] = [c.rules_version == rules.VERSION]
        if self.query:
            text = self.query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            out.append(
                or_(
                    c.mint.like(f"{text}%", escape="\\"),
                    c.symbol.ilike(f"%{text}%", escape="\\"),
                    c.name.ilike(f"%{text}%", escape="\\"),
                )
            )
        if self.strategy:
            out.append(c.strategy.in_(self.strategy))
        for name in (
            "column", "state", "market_class", "phase", "security", "quality", "sample",
            "rejection",
        ):  # fmt: skip
            value = getattr(self, name)
            if value:
                out.append(c[name] == value)
        if self.priority:
            low, high = PRIORITIES[self.priority]
            out.append(and_(c.priority >= low, c.priority < high))
        if self.reason:
            # Any check that was not passed, as the counts of the reasons are made.
            key = self.reason.replace("%", "").replace("_", "\\_")
            out.append(c.failed.like(f"%,{key},%", escape="\\"))
        if self.wallet:
            w = s.signal_wallets.c
            out.append(c.key.in_(select(w.key).where(w.address == self.wallet)))
        if self.mints:
            out.append(c.mint.in_(self.mints))
        if self.since is not None:
            out.append(c.signal_at >= self.since)
        if self.until is not None:
            out.append(c.signal_at < self.until)
        return out


def _timing(
    signal: Any, first: Any, stored_by: timing.Available, base_at: datetime | None
) -> dict[str, Any]:
    """The way of a signal up to its original decision, as it was stored: later ones only
    close it and never replace it. When the rows it used were written lies in other stores;
    here their own stamps count, with the assumed time until they can be read."""
    gates_ = {str(g["key"]): g for g in first.document["gates"]}
    received = utc(signal.available_at)
    safety = gates_.get("security")
    reading = dict((signal.document.get("market") or {}).get("market_intelligence") or {})
    others = []
    if reading.get("status") in ("AVAILABLE", "STALE") and reading.get("recorded_at"):
        others.append(
            timing.available(
                recorded_at=utc(datetime.fromisoformat(str(reading["recorded_at"]))),
                bound=timing.EVALUATED, source="mi_score_history",
            )
        )  # fmt: skip
    if safety is not None and safety.get("at"):
        at = utc(datetime.fromisoformat(str(safety["at"])))
        others.append(
            timing.available(recorded_at=at, bound=timing.STORED, source="wi_market_security")
        )
    case_ = timing.stored_case(
        signal_at=utc(signal.signal_at),
        valid_until=utc(signal.signal_at)
        + timedelta(seconds=rules.VALID_SECONDS[signal.strategy]),
        received_at=received, decided_at=utc(first.decided_at),
        stamped_at=utc(first.recorded_at), stored_by=stored_by, others=others,
    )  # fmt: skip
    found = timing.timeline(
        case_, received_at=received, detected_at=utc(signal.recorded_at),
        delay=rules.PRIMARY["delay"], safety=None if safety is None else str(safety["status"]),
    )  # fmt: skip
    return {
        **{k: _iso(v) if isinstance(v, datetime) else v for k, v in found.items()},
        # The entry the evaluation prices, from the moment it counts from itself: the receipt,
        # the block time of a reconstruction, or the reading that completed a signal.
        "modelled_entry_at": None if base_at is None
        else _iso(base_at + timedelta(seconds=rules.PRIMARY["delay"])),
        "proofs": [
            *(
                []
                if safety is None
                else [
                    {
                        "name": "Sicherheitsnachweis", "status": str(safety["status"]),
                        "reason": safety["reason"], "at": safety["at"],
                    }
                ]
            ),
            {
                # Five unbroken minutes before the signal; not proven is not refuted.
                "name": "Fenster vor dem Signal",
                "status": "PASS" if signal.document["features"].get("course_proven") else "UNKNOWN",
                "reason": None if signal.document["features"].get("course_proven")
                else "WINDOW_NOT_PROVEN",
                "at": None,
            },
        ],
        # Used by the decision as well, but without the moment they were written: so the
        # moment above is no bound for them.
        "evidence_unchecked": ["Wallet-Historie", "Beobachtungszeilen", "Wallet-Beziehungen"],
    }  # fmt: skip


def _iso(value: datetime | None) -> str | None:
    return None if value is None else utc(value).isoformat()


def item(row: Any) -> dict[str, Any]:
    """One signal as lists show it."""
    names = (
        "key", "strategy", "mint", "symbol", "name", "state", "column", "reason", "market_class",
        "phase", "security", "quality", "score", "possible", "priority", "groups", "wallets",
        "liquidity", "age_seconds", "expected", "expected_low", "cases", "net", "outcome",
        "rejection", "mode", "sample", "is_fixture",
    )  # fmt: skip
    return {
        **{n: getattr(row, n) for n in names},
        "state_name": STATE_NAMES[State(row.state)],
        "failed": [gates.NAMES.get(k, k) for k in row.failed.split(",") if k],
        "qualified": row.qualified,
        "reason_text": reason_text(row.reason),
        "signal_at": _iso(row.signal_at),
        "valid_until": _iso(row.valid_until),
        "decided_at": _iso(row.decided_at),
    }


def reason_text(reason: str) -> str:
    """The stored reason in German."""
    fixed = {
        "TRIGGERED": "Auslöser erkannt",
        "CHECKS_STARTED": "Pflichtprüfungen begonnen",
        "ALL_CHECKS_PASSED": "Alle Pflichtprüfungen bestanden",
        "ENTRY_PROVEN": "Hypothetischer Einstieg belegt",
        "EXIT_PROVEN": "Hypothetischer Ausstieg belegt",
        "SECURITY_FAILED": "Sicherheitsprüfung vor dem Einstieg nicht bestanden",
        "CREATOR_SOLD": "Creator hat vor dem Einstieg verkauft",
        "KNOWN_TOO_LATE": "Alle Prüfungen bestanden, aber erst nach Ablauf bekannt",
    }
    if reason in fixed:
        return fixed[reason]
    head, _, rest = reason.partition(";")
    if head == "VALIDITY_ENDED":
        return "Gültigkeit abgelaufen, offen: " + reason_text(rest)
    if head == "NO_ENTRY":
        return "Kein belegter Einstieg: " + GAPS.get(rest, rest)
    key, _, status = reason.partition(":")
    if key in gates.NAMES:
        text = {"REJECTED": "nicht bestanden", "STALE": "veraltet", "INCOMPLETE": "unvollständig"}
        return f"{gates.NAMES[key]} {text.get(status, 'unbekannt')}"
    return GAPS.get(reason, reason)


GAPS: Final[dict[str, str]] = {
    "NOT_OBSERVED": "Markt war nicht beobachtet",
    "OBSERVATION_ENDED": "Beobachtung endete vorher",
    "CONNECTION_INTERRUPTED": "Verbindung unterbrochen",
    "MESSAGES_MISSING": "Meldungen fehlen",
    "UNSUPPORTED_TRANSACTION": "Transaktion nicht lesbar",
    "MARKET_MIGRATED": "Markt zu PumpSwap gewechselt",
    "FEE_TIER_UNKNOWN": "Gebührenstufe unbekannt",
    "TRADERS_NOT_RECORDED": "Händler nicht aufgezeichnet",
    "UNSUPPORTED_MARKET": "Handelsplatz nicht unterstützt",
    **execution.GAPS,
}


class Views:
    def __init__(self, store: async_sessionmaker[AsyncSession]) -> None:
        self.store = store

    async def _ready(self, session: AsyncSession) -> None:
        why = await persistence.usable(session)
        if why is not None:
            raise NotAvailable(why)

    async def overview(self, now: datetime) -> dict[str, Any]:
        c = s.current.c
        async with self.store() as session:
            await self._ready(session)
            rows = await session.execute(
                select(c.column, c.state, func.count().label("n"))
                .where(c.rules_version == rules.VERSION)
                .group_by(c.column, c.state)
            )
            columns = {k: 0 for k in COLUMN_NAMES}
            states = {str(k): 0 for k in STATE_NAMES}
            for r in rows:
                columns[r.column] += r.n
                states[r.state] += r.n
            by = {
                name: {
                    str(k): n
                    for k, n in await session.execute(
                        select(c[name], func.count())
                        .where(c.rules_version == rules.VERSION)
                        .group_by(c[name])
                    )
                }
                for name in (
                    "strategy", "mode", "sample", "quality", "security", "market_class", "phase",
                )
            }  # fmt: skip
            span = (
                await session.execute(
                    select(func.min(c.signal_at), func.max(c.signal_at)).where(
                        c.rules_version == rules.VERSION
                    )
                )
            ).one()
            fixtures = await session.scalar(
                select(func.count()).select_from(s.current).where(c.is_fixture.is_(True))
            )
            beat = await runner.get_state(session, service.KEY)
            activation = await operate.activation(session)
            last = await runner.get_state(session, runner.LAST)
            source = await runner.get_state(session, runner.SOURCE) or {}
            group = await runner.get_state(session, "conspicuous_group") or []
            stages = await evaluation.get(session, "stages")
            frozen = await runner.frozen(session)
            waiting = await session.scalar(
                select(func.count()).select_from(s.mints).where(s.mints.c.stale.is_(True))
            )
        active = operate.state_of(activation)
        newest = source.get("trade")
        stale = newest is None or now - datetime.fromisoformat(newest) > STALE_AFTER
        return {
            "available": True,
            "now": now.isoformat(),
            "columns": [
                {"key": k, "name": COLUMN_NAMES[k], "count": n} for k, n in columns.items()
            ],
            "states": states,
            "total": sum(columns.values()),
            "fixtures": fixtures or 0,
            "by": by,
            "period": {"from": _iso(span[0]), "until": _iso(span[1])},
            "service": {
                "state": service.health(beat, active, now),
                "name": service.STATES[service.health(beat, active, now)],
                "heartbeat_at": (beat or {}).get("heartbeat_at"),
                "last_error": (beat or {}).get("last_error"),
                "activation": active,
            },
            "last_run": last,
            "source": {**source, "stale": stale},
            "markets_waiting": waiting or 0,
            "conspicuous_group": len(group),
            "stages": {} if stages is None else stages.value,
            "frozen": {k: v.isoformat() for k, v in frozen.items()},
            "rules_version": rules.VERSION,
            "trade_release": "NOT_GRANTED",
        }

    async def _staged(self, session: AsyncSession, chosen: Filter) -> Filter:
        """A validation level belongs to a strategy: the filter becomes its strategies."""
        if chosen.stage is None:
            return chosen
        row = await evaluation.get(session, "stages")
        having = {k for k, v in (row.value if row else {}).items() if v["stage"] == chosen.stage}
        wanted = sorted(having & set(chosen.strategy or having)) or ["-"]
        return replace(chosen, strategy=tuple(wanted), stage=None)

    async def signals(
        self, chosen: Filter, *, sort: str = "signal_at", descending: bool = True,
        limit: int = PAGE, offset: int = 0,
    ) -> dict[str, Any]:  # fmt: skip
        column = SORTS[sort]
        order = column.desc().nulls_last() if descending else column.asc().nulls_last()
        async with self.store() as session:
            await self._ready(session)
            conditions = (await self._staged(session, chosen)).conditions()
            total = await session.scalar(
                select(func.count()).select_from(s.current).where(*conditions)
            )
            rows = (
                await session.execute(
                    select(s.current)
                    .where(*conditions)
                    .order_by(order, s.current.c.key)
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return {"total": total or 0, "limit": limit, "offset": offset, "items": [*map(item, rows)]}

    async def radar(self, chosen: Filter) -> dict[str, Any]:
        """The signals of the highest priority, and how many are not drawn."""
        found = await self.signals(chosen, sort="priority", limit=RADAR)
        return {**found, "hidden": max(0, found["total"] - len(found["items"]))}

    async def pipeline(self, chosen: Filter) -> dict[str, Any]:
        c = s.current.c
        out = []
        async with self.store() as session:
            await self._ready(session)
            conditions = (await self._staged(session, chosen)).conditions()
            counts = {
                k: n
                for k, n in await session.execute(
                    select(c.column, func.count()).where(*conditions).group_by(c.column)
                )
            }
            for key, name in COLUMN_NAMES.items():
                rows = await session.execute(
                    select(s.current)
                    .where(*conditions, c.column == key)
                    .order_by(c.signal_at.desc(), c.key)
                    .limit(CARDS)
                )
                cards = [item(r) for r in rows]
                total = counts.get(key, 0)
                out.append(
                    {
                        "key": key,
                        "name": name,
                        "total": total,
                        "hidden": total - len(cards),
                        "states": [STATE_NAMES[State(x)] for x in lifecycle.COLUMNS[key]],
                        "items": cards,
                    }
                )
        return {"columns": out}

    async def detail(self, key: str) -> dict[str, Any] | None:
        async with self.store() as session:
            await self._ready(session)
            signal = (
                await session.execute(select(s.signals).where(s.signals.c.key == key))
            ).one_or_none()
            if signal is None:
                return None
            row = (
                await session.execute(select(s.current).where(s.current.c.key == key))
            ).one_or_none()
            if row is None:  # stored a moment ago and not decided yet
                return None
            decided = (
                await session.execute(
                    select(s.decisions).where(s.decisions.c.key == key).order_by(s.decisions.c.seq)
                )
            ).all()
            steps = (
                await session.execute(
                    select(s.transitions)
                    .where(s.transitions.c.key == key)
                    .order_by(s.transitions.c.seq)
                )
            ).all()
            outcome = (
                await session.execute(select(s.outcomes).where(s.outcomes.c.key == key))
            ).one_or_none()
            c = s.current.c
            together = (
                await session.execute(
                    select(s.current)
                    .where(
                        c.mint == signal.mint, c.episode == signal.episode, c.key != key,
                        c.rules_version == signal.rules_version,
                    )
                    .order_by(c.signal_at)
                    .limit(20)
                )
            ).all()  # fmt: skip
            others = await session.scalar(
                select(func.count())
                .select_from(s.current)
                .where(c.mint == signal.mint, c.rules_version == signal.rules_version)
            )
            trading = await evaluation.get(session, "profiles")
            stamp = utc(decided[0].recorded_at) if decided else None
            stored_by = None if stamp is None else (await storing.ends(session, [stamp]))[stamp]
        document = dict(signal.document)
        named = {w["address"] for w in document["wallets"]}
        before = document["features"].pop("price_before", [])
        last = decided[-1].document if decided else None
        result: dict[str, Any] | None = None
        if outcome is not None:
            found = outcome.document
            settled = execution.primary(found)
            result = {
                "base_at": _iso(outcome.base_at),
                "resolved": outcome.resolved,
                "updated_at": _iso(outcome.updated_at),
                "path": found["path"],
                "horizons": found["horizons"],
                "primary": _settled(settled),
                "exits": {
                    code: _settled(
                        execution.settle(
                            found, delay=rules.PRIMARY["delay"], size=rules.PRIMARY["size"],
                            cost=rules.PRIMARY["cost"], leave=code,
                        )
                    )
                    for code in rules.EXITS
                },
            }  # fmt: skip
        return {
            "signal": item(row),
            "timing": None
            if stored_by is None
            else _timing(
                signal, decided[0], stored_by, None if outcome is None else utc(outcome.base_at)
            ),
            "candidate": document,
            "price_before": before,
            "computed_at": _iso(signal.recorded_at),
            "source_key": signal.source_key,
            "rules_version": signal.rules_version,
            "decision": last,
            "decisions": [
                {
                    "seq": d.seq,
                    "state": d.state,
                    "state_name": STATE_NAMES[State(d.state)],
                    "reason": reason_text(d.reason),
                    "decided_at": _iso(d.decided_at),
                    "recorded_at": _iso(d.recorded_at),
                    "mode": d.mode,
                }
                for d in decided
            ],
            "history": [
                {
                    "state": x.state,
                    "state_name": STATE_NAMES[State(x.state)],
                    "at": _iso(x.at),
                    "reason": reason_text(x.reason),
                    "recorded_at": _iso(x.recorded_at),
                }
                for x in steps
            ],
            "outcome": result,
            "same_opportunity": [item(r) for r in together],
            "signals_of_token": others or 0,
            # How these wallets trade as known today, never part of the decision.
            "profiles": {
                p["address"]: p for p in (trading.value if trading else []) if p["address"] in named
            },
            "profiles_at": None if trading is None else _iso(trading.as_of),
            "plan": {
                "entry": f"{rules.PRIMARY['delay']} s nach dem Signal zum dann belegten Marktstand",
                "exit": rules.EXITS[rules.PRIMARY["exit"]]["rule"],
                "size": rules.PRIMARY["size"],
                "cost": COSTS[rules.PRIMARY["cost"]],
                "invalidation": [
                    "Sicherheitsprüfung schlägt vor dem Einstieg fehl",
                    "Creator verkauft vor dem Einstieg",
                    "Gültigkeit endet ohne vollständige Belege",
                ],
            },
        }

    async def scenario(
        self, key: str, *, delay: int, size: int, cost: str, leave: str
    ) -> dict[str, Any] | None:
        """The signal and its earlier comparable cases under other assumptions."""
        d = str(delay)
        o = s.outcomes.c

        def columns(when: str, name: str) -> list[Any]:
            return [
                o.document[("entries", when)].label(f"entry_{name}"),
                o.document[("exits", when, leave)].label(f"exit_{name}"),
            ]

        async with self.store() as session:
            await self._ready(session)
            own = (
                await session.execute(
                    select(
                        s.outcomes, s.current.c.decided_at,
                        *columns(d, "own"),
                    )
                    .join(s.current, s.current.c.key == o.key)
                    .where(o.key == key)
                )
            ).one_or_none()  # fmt: skip
            if own is None:
                return None
            rows = (
                await session.execute(
                    select(
                        o.key, o.mint, o.episode, o.signal_at, o.exit_at, o.market_class,
                        *columns(d, "own"), *columns(str(rules.DELAYS[0]), "first"),
                    )
                    .where(
                        o.strategy == own.strategy, o.rules_version == own.rules_version,
                        o.supported.is_(True), o.signal_at < own.signal_at, o.key != key,
                        o.is_fixture.is_(own.is_fixture),
                    )
                    .order_by(o.signal_at.desc(), o.key)
                    .limit(MAX_SCENARIO)
                )
            ).all()  # fmt: skip
            last = await session.scalar(
                select(s.decisions.c.document["expected"]["as_of"].as_string())
                .where(s.decisions.c.key == key)
                .order_by(s.decisions.c.seq.desc())
                .limit(1)
            )
        decided = utc(own.decided_at) if last is None else datetime.fromisoformat(last)
        return await asyncio.to_thread(_scenario, own, rows, decided, delay, size, cost, leave)

    async def rejected(
        self, chosen: Filter, *, limit: int = PAGE, offset: int = 0
    ) -> dict[str, Any]:
        only = Filter(**{**chosen.__dict__, "column": "REJECTED"})
        found = await self.signals(only, limit=limit, offset=offset)
        keys = [i["key"] for i in found["items"]]
        async with self.store() as session:
            rows = await session.execute(
                select(s.decisions).where(s.decisions.c.key.in_(keys)).order_by(s.decisions.c.seq)
            )
            newest = {r.key: r.document for r in rows}
            outcomes = {
                r.key: r.document
                for r in await session.execute(
                    select(s.outcomes.c.key, s.outcomes.c.document).where(
                        s.outcomes.c.key.in_(keys)
                    )
                )
            }
            summary = await evaluation.get(session, "rejected")
        for entry in found["items"]:
            document = newest.get(entry["key"]) or {}
            entry["failed"] = [
                {"key": g["key"], "name": g["name"], "status": g["status"], "value": g["value"]}
                for g in document.get("gates", [])
                if g["status"] not in ("PASS", "NOT_APPLICABLE")
            ]
            own = outcomes.get(entry["key"])
            entry["horizons"] = {} if own is None else own["horizons"]
            entry["result"] = None if own is None else _settled(execution.primary(own))
            entry["rejection_name"] = rejections.CLASSES.get(entry["rejection"] or "")
        return {
            **found,
            "summary": None if summary is None else summary.value,
            "as_of": None if summary is None else _iso(summary.as_of),
            "classes": rejections.CLASSES,
        }

    async def performance(
        self, name: str, *, since: datetime | None = None, until: datetime | None = None
    ) -> dict[str, Any]:
        """A stored period, or a custom one computed from at most 5,000 cases each."""
        async with self.store() as session:
            await self._ready(session)
            stages = await evaluation.get(session, "stages")
            if name != "custom":
                row = await evaluation.get(session, f"period:{name}")
                value = None if row is None else {**row.value, "as_of": _iso(row.as_of)}
            else:
                cases, total = await evaluation._cases(
                    session, since=since, until=until, limit=MAX_CUSTOM
                )
        if name == "custom":
            strategies = await asyncio.to_thread(evaluation.period, cases, "custom")
            value = {
                "from": _iso(since),
                "until": _iso(until),
                "strategies": plain(strategies),
                "truncated": any(total[k] > MAX_CUSTOM for k in total),
            }
        return {
            "period": name,
            "samples": evaluation.SAMPLES,
            "result": value,
            "stages": {} if stages is None else stages.value,
            "stage_names": rules.STAGES,
            "strategies": {k: v["name"] for k, v in rules.STRATEGIES.items()},
        }

    async def research(self) -> dict[str, Any]:
        """Sensitivities, comparison groups, books, the score's check and the wallets."""
        out: dict[str, Any] = {}
        async with self.store() as session:
            await self._ready(session)
            for name in ("deep", "books", "ablation", "wallets", "profiles", "counts"):
                row = await evaluation.get(session, name)
                out[name] = None if row is None else row.value
                out["as_of"] = out.get("as_of") or (None if row is None else _iso(row.as_of))
            out["conspicuous_group"] = await runner.get_state(session, "conspicuous_group") or []
        return {
            **out,
            "samples": evaluation.SAMPLES,
            "same_as": evaluation.SAME_AS,
            "exits": {k: v["name"] for k, v in rules.EXITS.items()},
            "modes": rules.GROUP_MODES,
        }

    async def methodology(self) -> dict[str, Any]:
        """The rules as they are applied. Needs no store."""
        return {
            "rules_version": rules.VERSION,
            "document": plain(rules.document()),
            "strategies": rules.STRATEGIES,
            "states": {str(k): v for k, v in STATE_NAMES.items()},
            "columns": COLUMN_NAMES,
            "components": [
                {
                    "key": k,
                    "name": rules.COMPONENTS[k],
                    "of": of,
                    "not_applicable": [x for x, own in rules.NOT_APPLICABLE.items() if k in own],
                }
                for k, of in rules.WEIGHTS.items()
            ],
            "gates": gates.NAMES,
            "stages": rules.STAGES,
            "phases": rules.PHASES,
            "classes": rules.CLASSES,
            "exits": rules.EXITS,
            "costs": COSTS,
            "rejections": rejections.CLASSES,
            "agents": agents.TASKS,
            "baselines": evaluation.BASELINES,
            "hypotheses": [plain(rules.hypothesis(x)) for x in ("D", "E")],
            "trade_release": "NOT_GRANTED",
        }


def _settled(found: execution.Settled) -> dict[str, Any]:
    return {
        "status": found.status,
        "reason": None if found.reason is None else GAPS.get(found.reason, found.reason),
        "entry_at": _iso(found.entry_at),
        "exit_at": _iso(found.exit_at),
        "hold": None
        if found.exit_at is None or found.entry_at is None
        else round((found.exit_at - found.entry_at).total_seconds()),
        "parts": None if found.parts is None else dict(found.parts),
        "trigger": found.trigger,
        "impact_flag": found.impact_flag,
    }


def _scenario(
    own: Any, rows: Sequence[Any], decided: datetime, delay: int, size: int, cost: str, leave: str
) -> dict[str, Any]:
    def one(row: Any, name: str, when: int) -> execution.Settled:
        entry, leaving = getattr(row, f"entry_{name}"), getattr(row, f"exit_{name}")
        if entry is None:
            return execution.Settled(execution.NO_ENTRY, "NOT_COMPUTED")
        return execution.price_case(entry, leaving or {"status": execution.UNRESOLVED}, size, cost)

    # The same cases the stored expected value of the decision was made of: closed and
    # recorded before its hour, not older than its span, the same market class if that
    # one has enough of them.
    hour = decided.replace(minute=0, second=0, microsecond=0)
    since = hour - timedelta(days=rules.EVIDENCE_DAYS)
    hold = timedelta(seconds=rules.EXITS[leave].get("seconds") or rules.MAX_HOLD)
    known: list[tuple[Any, execution.Settled]] = []
    seen: set[tuple[str, str]] = set()
    for row in reversed(rows):  # the first signal of an opportunity counts
        if (row.mint, row.episode) in seen:
            continue
        seen.add((row.mint, row.episode))
        found = one(row, "own", delay)
        ended = found.exit_at or (None if found.entry_at is None else found.entry_at + hold)
        if ended is not None and since <= ended + execution.LAG < hour:
            known.append((row, found))
    same = [x for x in known if x[0].market_class == own.market_class]
    alike = sum(1 for _, found in same if found.parts is not None) >= rules.MIN_CASES
    positions: list[stats.Position] = []
    effects: list[int] = []
    impacts: list[int] = []
    unresolved = no_entry = 0
    for row, found in same if alike else known:
        if found.status == execution.UNRESOLVED:
            unresolved += 1
        elif found.status == execution.NO_ENTRY:
            no_entry += 1
        if found.parts is None or found.entry_at is None or found.exit_at is None:
            continue
        p = found.parts
        impacts.append(p["impact"])
        positions.append(
            stats.Position(
                row.key, row.mint, row.key, None, found.entry_at, found.exit_at, size, p["gross"],
                p["trading"], p["impact"], p["slippage"], p["network"],
                p["priority"] + p["tip"] + p["rent"], p["net"],
            )
        )  # fmt: skip
        first = one(row, "first", rules.DELAYS[0])
        if first.net is not None:
            effects.append(p["net"] - first.net)
    enough = len(positions) >= rules.MIN_CASES
    n = len(positions)
    bounds = stats.interval(positions, f"scenario:{delay}:{size}:{cost}:{leave}") if n else {}
    entered = n + unresolved
    loss = execution.loss_if_unresolved(size, cost)

    def average(values: Sequence[int]) -> int | None:
        return round(sum(values) / len(values)) if enough and values else None

    gross = average([p.gross for p in positions])
    net = average([p.net for p in positions])
    primary = {k: rules.PRIMARY[k] for k in ("delay", "size", "cost", "exit")}
    chosen = {"delay": delay, "size": size, "cost": cost, "exit": leave}
    return {
        "chosen": chosen,
        "primary": chosen == primary,
        "computable": enough,
        "reason": None if enough else f"nur {n} von mindestens {rules.MIN_CASES} Vergleichsfällen",
        "cases": n,
        "scope": own.market_class if alike else "ALL",
        "tokens": len({p.mint for p in positions}),
        "unresolved": unresolved,
        "no_entry": no_entry,
        "gross": gross,
        "net": net,
        "costs": None if gross is None or net is None else gross - net,
        "impact": average(impacts),
        "delay_effect": average(effects) if len(effects) >= rules.MIN_CASES else None,
        "low": bounds.get("low") if enough else None,
        "high": bounds.get("high") if enough else None,
        "conservative": round((sum(p.net for p in positions) + loss * unresolved) / entered)
        if enough and entered
        else None,
        "basis": "frühere Fälle derselben Strategie, vor der Entscheidung abgeschlossen, "
        "auch ohne Sicherheitsnachweis",
        "own": _settled(one(own, "own", delay)),
        "options": {
            "delays": rules.DELAYS,
            "sizes": rules.SIZES,
            "costs": COSTS,
            "exits": {k: v["name"] for k, v in rules.EXITS.items()},
        },
    }


__all__ = ["Filter", "NotAvailable", "Views", "expectancy", "item", "reason_text"]


def unavailable(reason: str) -> Mapping[str, Any]:
    texts = {
        "SIGNAL_STORE_NOT_CONFIGURED": "Der Signalspeicher ist noch nicht eingerichtet.",
        "SIGNAL_STORE_MISCONFIGURED": "Die Adresse des Signalspeichers ist nicht zulässig.",
        "SIGNAL_STORE_UNREACHABLE": "Der Signalspeicher antwortet gerade nicht.",
        persistence.MISSING: "Der Signalspeicher ist noch nicht angelegt.",
        persistence.OTHER: "Der Signalspeicher hat eine andere Version als dieses Programm.",
    }
    return {"available": False, "reason": reason, "text": texts.get(reason, reason)}
