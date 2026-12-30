"""The evaluation over many signals: computed by the run, only read by the pages.

Two samples stand side by side and are never mixed. `secure` holds the cases whose
safety was proven at the moment the entry counts from, the frozen primary
comparison. `research` holds every case in a supported market, whatever its safety
check said: it shows what the raw idea would have made and is always labelled as
such. A hypothesis of this package is judged by neither, but by the cases that
passed every required check, at planned moments and once each.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.signals import (
    execution,
    expectancy,
    portfolio,
    profiles,
    rejections,
    rules,
    scoring,
)
from src.solana.signals import sql as s
from src.solana.signals.contracts import plain
from src.solana.signals.expectancy import Case
from src.solana.wallets import sql as t
from src.solana.wallets.research import rules as research
from src.solana.wallets.research import stats
from src.solana.wallets.research.history import utc

KEY: Final = "last_evaluation"
MAX_PROFILES: Final = 2_000  # wallets whose own trading is described
MAX_CASES: Final = 20_000  # the newest per strategy; more is said, not silently cut
PATIENCE: Final = timedelta(days=1)  # how long a look waits for a market that failed
SETTLED: Final = timedelta(hours=1)  # until the last outcome of a span is also stored
PERIODS: Final[dict[str, timedelta | None]] = {
    "24h": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "all": None,
}
SAMPLES: Final = {
    "secure": "Sicherheit vor dem Signal belegt",
    "research": "Forschung: auch ohne Sicherheitsnachweis",
}
BASELINES: Final[dict[str, dict[str, Any]]] = {
    "NONE": {"name": "Kein Einstieg", "rule": "nichts tun: 0 SOL, keine Kosten"},
    "RANDOM": {"name": "Zufälliger Einstieg", "rule": "zufälliger Trade im selben Markt"},
    "FIRST_SECURE": {
        "name": "Erster geprüfter Zeitpunkt",
        "rule": "erster Trade nach bestandener Sicherheitsprüfung",
    },
    "M": {"name": "Einfaches Momentum", "rule": "steigender Kurs ohne weitere Bedingung"},
    "A1": {"name": "Nachahmung ohne Qualitätsfilter", "rule": "jeder beobachtete Erstkauf"},
    "A2_CONTROL": {
        "name": "Nachahmung schwacher Wallets",
        "rule": "wie A, aber für Wallets ohne positives Ergebnis",
    },
}
# Two groups of the order are strategies of their own: consensus without market
# confirmation is B, market confirmation without consensus is C.
SAME_AS: Final = {"CONSENSUS_ONLY": "B", "MARKET_ONLY": "C"}


async def _links(session: AsyncSession, strategy: str) -> dict[str, frozenset[str]]:
    """Every wallet of a signal and its presumed group. Both are addresses."""
    w, c = s.signal_wallets.c, s.current.c
    found: dict[str, set[str]] = defaultdict(set)
    for r in await session.execute(
        select(w.key, w.address, w.group)
        .join(s.current, c.key == w.key)
        .where(c.strategy == strategy, c.rules_version == rules.VERSION)
    ):
        found[r.key] |= {r.address, r.group}
    return {k: frozenset(v) for k, v in found.items()}


async def _cases(
    session: AsyncSession, *, since: datetime | None = None, until: datetime | None = None,
    limit: int = MAX_CASES,
) -> tuple[dict[str, list[Case]], dict[str, int]]:  # fmt: skip
    c, o = s.current.c, s.outcomes.c
    out: dict[str, list[Case]] = {x: [] for x in rules.STRATEGIES}
    total: dict[str, int] = {}
    for strategy in rules.STRATEGIES:
        conditions = [
            c.strategy == strategy, c.rules_version == rules.VERSION, c.is_fixture.is_(False),
        ]  # fmt: skip
        if since is not None:
            conditions.append(c.signal_at >= since)
        if until is not None:
            conditions.append(c.signal_at < until)
        total[strategy] = (
            await session.scalar(select(func.count()).select_from(s.current).where(*conditions))
            or 0
        )
        links = {} if strategy in rules.WALLET_FREE else await _links(session, strategy)
        rows = await session.execute(
            select(
                c.key, c.mint, c.signal_at, o.base_at, c.episode, c.market_class,
                c.phase, o.security, c.state, o.supported, c.sample, c.quality, c.qualified,
                o.document["entries"].label("entries"), o.document["exits"].label("exits"),
            )
            .join(s.outcomes, o.key == c.key)
            .where(*conditions)
            .order_by(c.signal_at.desc(), c.key)
            .limit(limit)
        )  # fmt: skip
        for r in rows:
            out[strategy].append(
                Case(
                    r.key, strategy, r.mint, utc(r.signal_at), utc(r.base_at), r.episode,
                    links.get(r.key, frozenset()), r.market_class, r.phase, r.security, r.state,
                    r.supported, {"entries": r.entries, "exits": r.exits}, r.sample == "FORWARD",
                    r.qualified,
                )
            )  # fmt: skip
    return out, total


async def _comparisons(session: AsyncSession) -> dict[str, list[Case]]:
    c = s.comparisons.c
    out: dict[str, list[Case]] = defaultdict(list)
    for r in await session.execute(
        select(s.comparisons).where(c.rules_version == rules.VERSION, c.is_fixture.is_(False))
    ):
        at = utc(r.signal_at)
        out[r.variant].append(
            Case(
                r.key, r.variant, r.mint, at, utc(r.base_at),
                str(int(at.timestamp()) // rules.EPISODE),
                frozenset({r.group} if r.group else ()), r.market_class, r.phase,
                r.security, "COMPARISON", r.market_kind in rules.SUPPORTED_KINDS, r.outcome,
            )
        )  # fmt: skip
    return out


def pick(cases: Sequence[Case], sample: str) -> list[Case]:
    return [c for c in cases if sample == "research" or c.security == "PASS"]


def _distribution(positions: Sequence[stats.Position]) -> list[dict[str, Any]]:
    edges = (-1.0, -0.5, -0.25, -0.1, -0.05, 0.0, 0.05, 0.1, 0.25, 0.5, 1.0)
    counts: Counter[int] = Counter()
    for p in positions:
        value = p.net / p.size
        counts[sum(1 for e in edges if value > e)] += 1
    labels = ["unter −100 %"]
    labels += [f"{a:.0%} bis {b:.0%}" for a, b in zip(edges, edges[1:], strict=False)]
    labels += ["über 100 %"]
    return [
        {"label": x.replace("%", " %").replace("-", "−"), "count": counts[i]}
        for i, x in enumerate(labels)
    ]


def _split(cases: Sequence[Case], name: str, seed: str) -> list[dict[str, Any]]:
    """The primary case per market class or phase."""
    groups: dict[str, list[Case]] = defaultdict(list)
    for case in cases:
        groups[getattr(case, name)].append(case)
    rows = []
    for value, own in sorted(groups.items()):
        found = expectancy.sample(own)
        facts = stats.figures(found.positions, seed=f"{seed}:{value}")
        rows.append(
            {
                "value": value,
                "signals": len(own),
                "positions": facts["positions"],
                "unresolved": len(found.unresolved),
                "mean": facts.get("mean"),
                "low": (facts.get("interval") or {}).get("low"),
                "hit_rate": facts.get("hit_rate"),
            }
        )
    return rows


def _summary(cases: Sequence[Case], seed: str) -> dict[str, Any]:
    found = expectancy.sample(cases)
    facts = expectancy.evaluate(found, seed=seed)
    return {
        **facts,
        "qualified": sum(1 for c in expectancy.once(cases)[0] if c.qualified),
        "costs": expectancy.under_costs(cases, seed=seed),
        "curve": stats.curve(found.positions, limit=200),
        "distribution": _distribution(found.positions),
    }


def period(cases: Mapping[str, Sequence[Case]], label: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for strategy, own in cases.items():
        out[strategy] = {
            name: _summary(pick(own, name), f"{strategy}:{name}:{label}") for name in SAMPLES
        }
    return out


@dataclass(frozen=True)
class Look:
    """One planned moment at which a frozen hypothesis is judged, for good."""

    hypothesis: str
    strategy: str
    name: str
    verdict: str
    until: datetime
    document: dict[str, Any]


def _within(cases: Sequence[Case], since: datetime, until: datetime | None) -> list[Case]:
    return [c for c in cases if since <= c.signal_at and (until is None or c.signal_at < until)]


def _judge(
    own: Sequence[Case], rivals: Sequence[Case], since: datetime, until: datetime | None, seed: str
) -> dict[str, Any]:
    """The qualified forward cases of one span, beside the secure rivals of the same span."""
    ahead = [c for c in _within(own, since, until) if c.timely and c.qualified]
    beside = pick(_within(rivals, since, until), "secure")
    return {
        "facts": expectancy.evaluate(expectancy.sample(ahead), seed=seed),
        "against": expectancy.compare(ahead, beside, seed=f"{seed}:against"),
    }


def _wait() -> timedelta:
    """After its span a look waits for the last exit in it and for that outcome's storage."""
    return timedelta(seconds=rules.FINAL_AFTER) + SETTLED


def _followed(verdicts: Mapping[str, str]) -> bool:
    """Whether a confirmation is checked again after each further 30 days."""
    return verdicts.get(expectancy.LAST_LOOK) == "SUPPORTED" and not expectancy.taken_back(verdicts)


def schedule(
    frozen: Mapping[str, datetime], judged: Mapping[str, Mapping[str, Any]], now: datetime, *,
    missing: int = 0,
) -> list[dict[str, Any]]:  # fmt: skip
    """Every planned look: the end of its span, the earliest moment it can be taken, the
    latest one while markets are missing, and what it waits for."""
    out: list[dict[str, Any]] = []
    for strategy, start in frozen.items():
        name = rules.hypothesis(strategy)["id"]
        taken = judged.get(name, {})
        planned = list(research.HORIZONS_HOURS)
        if _followed({k: v.verdict for k, v in taken.items()}):
            planned.append(max(map(int, taken)) + rules.FOLLOW_UP_HOURS)
        for hours in planned:
            until = start + timedelta(hours=hours)
            earliest = until + _wait()
            latest = earliest + PATIENCE
            found = taken.get(str(hours))
            if found is not None:
                state = "TAKEN"
            elif now < until:
                state = "OBSERVING"
            elif now < earliest:
                state = "WAITING_FOR_EXITS"
            elif missing and now < latest:
                state = "WAITING_FOR_MARKETS"
            else:
                state = "DUE"
            out.append(
                {
                    "hypothesis": name, "strategy": strategy, "look": str(hours),
                    "frozen_at": start, "until": until, "earliest": earliest, "latest": latest,
                    "missing_markets": missing, "state": state,
                    "judged_at": None if found is None else found.judged_at,
                    "verdict": None if found is None else found.verdict,
                }
            )  # fmt: skip
    return out


async def due(session: AsyncSession, now: datetime, *, missing: int) -> bool:
    """Whether a planned look can be taken now. It needs no new signal for that."""
    planned = schedule(await frozen(session), await judged(session), now, missing=missing)
    return any(x["state"] == "DUE" for x in planned)


def looks(
    cases: Mapping[str, Sequence[Case]], groups: Mapping[str, Sequence[Case]],
    frozen: Mapping[str, datetime], known: Mapping[str, Mapping[str, str]], now: datetime,
    missing: int = 0,
) -> list[Look]:  # fmt: skip
    """The planned looks that are due and were not taken yet: 1, 7 and 30 days after the
    freeze, each over exactly its own span, once every exit in it had its time. After a
    confirmation each further 30 days are checked once and can only take it back. While
    `missing` markets could not be computed a look waits for them, but not for ever; then
    it says how many it went without."""
    out: list[Look] = []
    wait = _wait()
    for strategy, start in frozen.items():
        about = rules.hypothesis(strategy)
        name, taken, other = about["id"], known.get(about["id"], {}), about["against"]
        own = cases[strategy]
        rivals = cases[other] if other in cases else groups.get(other, [])
        for hours in research.HORIZONS_HOURS:
            until, look = start + timedelta(hours=hours), str(hours)
            if look in taken or now < until + wait + (PATIENCE if missing else timedelta(0)):
                continue
            found = _judge(own, rivals, start, until, f"{name}:{look}")
            verdict = expectancy.verdict(found["facts"], found["against"])
            about_look = {**found, "versus": other, "missing_markets": missing}
            out.append(Look(name, strategy, look, verdict, until, about_look))
        if not _followed(taken):
            continue
        step = timedelta(hours=rules.FOLLOW_UP_HOURS)
        until = start + timedelta(hours=int(expectancy.LAST_LOOK)) + step
        while now >= until + wait + (PATIENCE if missing else timedelta(0)):
            look = str(int((until - start) / timedelta(hours=1)))
            if look not in taken:
                found = _judge(own, rivals, until - step, until, f"{name}:{look}")
                if not expectancy.enough(found["facts"]):
                    verdict = "INSUFFICIENT_EVIDENCE"
                else:
                    good = expectancy.positive(found["facts"])
                    verdict = "SUPPORTED" if good else "NOT_SUPPORTED"
                about_look = {**found, "versus": other, "missing_markets": missing}
                out.append(Look(name, strategy, look, verdict, until, about_look))
                if verdict == "NOT_SUPPORTED":
                    break
            until += step
    return out


def _forward(
    cases: Mapping[str, Sequence[Case]], frozen: Mapping[str, datetime],
    known: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:  # fmt: skip
    """The level of the two hypotheses of this package, from their planned looks."""
    out = {}
    for strategy in ("D", "E"):
        about = rules.hypothesis(strategy)
        own = [c for c in cases[strategy] if c.qualified]
        behind = expectancy.evaluate(
            expectancy.sample([c for c in own if not c.timely]), seed=f"{strategy}:dev"
        )
        ahead = expectancy.sample([c for c in own if c.timely])
        taken = known.get(about["id"], {})
        out[strategy] = {
            "stage": expectancy.stage(behind, taken, frozen=strategy in frozen),
            "development": behind["figures"]["positions"],
            "forward": len(ahead.positions),
            "needed": expectancy.needed(ahead.positions)
            or behind["needed"]
            or rules.MINIMUMS["positions"],
            "source": about["id"],
            "frozen_at": frozen.get(strategy),
            "verdicts": dict(taken),
        }
    return out


def research_stage(rows: Sequence[Any], variant: str) -> dict[str, Any]:
    """The level of a frozen research strategy, exactly as its own protocol judged it.
    Only its last horizon settles anything; the earlier ones are looks on the way."""
    judged = {
        int(r.horizon_hours): r.results["bases"]["proven"][variant]["verdict"]
        for r in rows
        if variant in ((r.results or {}).get("bases") or {}).get("proven", {})
    }
    last = max(research.HORIZONS_HOURS)
    stage = {
        "SUPPORTED": "VALIDATED",
        "CONTRADICTED": "FAILED",
        "NOT_SUPPORTED": "FAILED",
        "INSUFFICIENT_EVIDENCE": "INSUFFICIENT_DATA",
    }.get(str(judged.get(last)), "FORWARD_TESTING")
    return {"stage": stage, "verdicts": {str(k): v for k, v in sorted(judged.items())}}


def deep(
    cases: Mapping[str, Sequence[Case]], groups: Mapping[str, Sequence[Case]]
) -> dict[str, Any]:
    """What is asked once over everything: sensitivities, splits, baselines, folds."""
    out: dict[str, Any] = {"strategies": {}, "baselines": {}, "comparisons": [], "grid": []}
    for strategy, own in cases.items():
        entry: dict[str, Any] = {}
        for name in SAMPLES:
            chosen = pick(own, name)
            seed = f"{strategy}:{name}"
            entry[name] = {
                "grid": expectancy.grid(chosen, seed=seed),
                "by_class": _split(chosen, "market_class", seed),
                "by_phase": _split(chosen, "phase", seed),
                "walk_forward": expectancy.walk_forward(chosen, seed=seed),
            }
        out["strategies"][strategy] = entry
    for variant, about in BASELINES.items():
        own = groups.get(variant, [])
        out["baselines"][variant] = {
            **about,
            **{
                name: expectancy.evaluate(
                    expectancy.sample(pick(own, name)), seed=f"{variant}:{name}"
                )
                for name in SAMPLES
            },
        }
    p_values: dict[str, float] = {}
    pairs = [(x, other) for x in cases for other in ("RANDOM", "FIRST_SECURE", "M", "A1")]
    pairs += [("D", "B"), ("D", "C"), ("E", "C"), ("A", "B")]
    every = {**groups, **cases}
    for name in SAMPLES:
        for left, right in pairs:
            seed = f"{left}-{right}:{name}"
            found = expectancy.compare(
                pick(every[left], name), pick(every.get(right, []), name), seed=seed
            )
            out["comparisons"].append({"sample": name, "left": left, "right": right, **found})
            if found["status"] == "COMPUTED":
                p_values[seed] = found["p_not_positive"]
    better = stats.benjamini_hochberg(p_values, rules.FDR_Q)
    for row in out["comparisons"]:
        row["survives_correction"] = f"{row['left']}-{row['right']}:{row['sample']}" in better
    for variant in sorted(v for v in groups if v.startswith("B") or v.startswith("E_")):
        facts = expectancy.evaluate(
            expectancy.sample(pick(groups[variant], "research")), seed=variant
        )
        figures = facts["figures"]
        out["grid"].append(
            {
                "variant": variant,
                "signals": facts["signals"],
                "positions": figures["positions"],
                "tokens": figures.get("tokens"),
                "unresolved": facts["unresolved"],
                "mean": figures.get("mean"),
                "median": figures.get("median"),
                "hit_rate": figures.get("hit_rate"),
                "low": facts["low"],
                "without_top1": figures.get("without_top1"),
                "p": (figures.get("interval") or {}).get("p_not_positive"),
            }
        )
    tested = {r["variant"]: r["p"] for r in out["grid"] if r["p"] is not None}
    passed = stats.benjamini_hochberg(tested, rules.FDR_Q)
    for row in out["grid"]:
        row["survives_correction"] = row["variant"] in passed
        row["tests"] = len(tested)
    return out


async def _judged(session: AsyncSession) -> tuple[list[Any], list[Any]]:
    """The newest decision and outcome of each signal that did not qualify, and the
    points of each priced case for the check of the score."""
    c, d, o = s.current.c, s.decisions.c, s.outcomes.c
    newest = select(d.key, func.max(d.seq).label("seq")).group_by(d.key).subquery()
    rows = (
        await session.execute(
            select(
                c.key, c.strategy, c.column, c.reason, c.rejection, c.net,
                d.document["gates"].label("gates"), d.document["components"].label("components"),
                o.document["entries"].label("entries"), o.document["exits"].label("exits"),
            )
            .join(newest, newest.c.key == c.key)
            .join(s.decisions, (d.key == newest.c.key) & (d.seq == newest.c.seq))
            .join(s.outcomes, o.key == c.key)
            .where(c.rules_version == rules.VERSION, c.is_fixture.is_(False))
            .order_by(c.signal_at.desc())
            .limit(MAX_CASES)
        )
    ).all()  # fmt: skip
    return [r for r in rows if r.column == "REJECTED"], [r for r in rows if r.net is not None]


def _rejected(rows: Sequence[Any]) -> dict[str, Any]:
    classes = Counter(r.rejection for r in rows)
    reasons: Counter[str] = Counter()
    for r in rows:
        for g in r.gates:
            if g["status"] not in ("PASS", "NOT_APPLICABLE"):
                reasons[g["key"]] += 1
    names = {g["key"]: g["name"] for r in rows for g in r.gates}
    nets: dict[str, int] = defaultdict(int)
    for r in rows:
        nets[r.rejection] += int(r.net or 0)
    return {
        "total": len(rows),
        "classes": {k: classes.get(k, 0) for k in rejections.CLASSES},
        # At the primary case and standard costs: what these would have lost and made.
        "avoided": nets["LOSS_AVOIDED"],
        "missed": nets["MISSED"],
        "reasons": [{"key": k, "name": names[k], "count": n} for k, n in reasons.most_common()],
        "filters": rejections.filters(
            [(r.gates, {"entries": r.entries, "exits": r.exits}) for r in rows]
        ),
    }


def _ablation(rows: Sequence[Any]) -> dict[str, Any]:
    return {
        strategy: scoring.ablation(
            [
                ({k["key"]: k["points"] for k in r.components}, int(r.net))
                for r in rows
                if r.strategy == strategy
            ]
        )
        for strategy in rules.STRATEGIES
    }


async def _own(session: AsyncSession) -> dict[str, list[dict[str, Any]]]:
    """The own closed positions of the wallets with the most of them."""
    c = s.wallet_positions.c
    chosen = (
        select(c.address)
        .where(c.is_fixture.is_(False))
        .group_by(c.address)
        .order_by(func.count().desc(), c.address)
        .limit(MAX_PROFILES)
        .subquery()
    )
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in await session.execute(
        select(s.wallet_positions).where(
            c.address.in_(select(chosen.c.address)), c.is_fixture.is_(False)
        )
    ):
        row = dict(r._mapping)
        row["opened_at"], row["closed_at"] = utc(row["opened_at"]), utc(row["closed_at"])
        found[r.address].append(row)
    return found


def wallets(cases: Sequence[Case], leads: Mapping[str, str]) -> list[dict[str, Any]]:
    """Strategy A per followed wallet: what is left of it after the delay."""
    own: dict[str, list[Case]] = defaultdict(list)
    for case in cases:
        if case.key in leads:
            own[leads[case.key]].append(case)
    rows = []
    for address, mine in own.items():
        found = expectancy.sample(mine)
        facts = stats.figures(found.positions, seed=f"wallet:{address}")
        if not facts["positions"]:
            continue
        by_delay = {}
        for delay in rules.DELAYS:
            nets = [p.net for p in expectancy.sample(mine, delay=delay).positions]
            by_delay[str(delay)] = round(sum(nets) / len(nets)) if nets else None
        few = facts["positions"] < rules.MIN_CASES
        rows.append(
            {
                "address": address,
                "signals": len(mine),
                "positions": facts["positions"],
                "tokens": facts["tokens"],
                "days": facts["days"],
                "net": facts["net"],
                "mean": facts["mean"],
                "without_top1": facts["without_top1"],
                "by_delay": by_delay,
                "low": (facts.get("interval") or {}).get("low"),
                "label": wallet_label(facts, few, found.unresolved_share),
            }
        )
    return sorted(rows, key=lambda r: (-r["net"], r["address"]))


def wallet_label(facts: Mapping[str, Any], few: bool, unresolved: float | None) -> str:
    """Interesting is not qualified, and qualified is not validated."""
    low = (facts.get("interval") or {}).get("low")
    rest = facts.get("without_top1")
    if few:
        return "INTERESTING" if facts["net"] > 0 else "TOO_FEW_CASES"
    if low is not None and low > 0 and (rest or 0) > 0 and (unresolved or 0) <= 0.2:
        return "STATISTICALLY_QUALIFIED"
    return "FOLLOWING_LOSES" if facts["mean"] <= 0 else "NOT_CONFIRMED"


async def put(session: AsyncSession, name: str, value: Any, now: datetime) -> None:
    values = {"as_of": now, "value": plain(value), "rules_version": rules.VERSION}
    done = await session.execute(update(s.results).where(s.results.c.name == name).values(**values))
    if not done.rowcount:  # type: ignore[attr-defined]
        await session.execute(insert(s.results).values(name=name, **values))


async def get(session: AsyncSession, name: str) -> Any:
    """A result of these rules. One of earlier rules is about other signals: not shown."""
    r = s.results.c
    query = select(s.results).where(r.name == name, r.rules_version == rules.VERSION)
    return (await session.execute(query)).one_or_none()


async def forward_rows(session: AsyncSession) -> tuple[list[Any], datetime | None]:
    """The running forward validation of the research, read and never touched."""
    rv, rp = t.research_validation, t.research_protocols
    rows = await session.execute(
        select(rv).where(rv.c.protocol == research.PROTOCOL).order_by(rv.c.horizon_hours)
    )
    cutoff = await session.scalar(select(rp.c.cutoff_at).where(rp.c.protocol == research.PROTOCOL))
    return list(rows.all()), None if cutoff is None else utc(cutoff)


async def frozen(session: AsyncSession) -> dict[str, datetime]:
    """The start of the forward sample per strategy, for the rules of this code."""
    current = {rules.hypothesis(x)["id"] for x in ("D", "E")}
    rows = await session.execute(select(s.hypotheses).where(s.hypotheses.c.id.in_(current)))
    return {r.strategy: utc(r.frozen_at) for r in rows}


async def judged(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """The looks that were taken, per hypothesis: each stands once and for good."""
    found: dict[str, dict[str, Any]] = defaultdict(dict)
    v = s.verdicts.c
    for r in await session.execute(select(v.hypothesis, v.look, v.verdict, v.judged_at)):
        found[r.hypothesis][r.look] = r
    return found


async def _taken(session: AsyncSession) -> dict[str, dict[str, str]]:
    rows = await judged(session)
    return {name: {look: r.verdict for look, r in own.items()} for name, own in rows.items()}


async def compute(
    store: async_sessionmaker[AsyncSession], source: async_sessionmaker[AsyncSession], *,
    now: datetime, settled: bool = True, missing: int = 0,
) -> None:  # fmt: skip
    """Everything the pages show about many signals. `settled` says that no market waits:
    only then may a planned look be taken, for it is never repeated."""
    async with source() as session:
        validations, cutoff = await forward_rows(session)
    async with store() as session:
        cases, total = await _cases(session)
        groups = await _comparisons(session)
        rejected, priced = await _judged(session)
        own = await _own(session)
        leads = {
            r.key: r.lead
            for r in await session.execute(
                select(s.signals.c.key, s.signals.c.document["lead"].as_string().label("lead"))
                .where(s.signals.c.strategy == "A", s.signals.c.rules_version == rules.VERSION)
            )
            if r.lead
        }  # fmt: skip
        starts, taken = await frozen(session), await _taken(session)

    def work() -> tuple[dict[str, Any], list[Look]]:
        out: dict[str, Any] = {}
        for name, span in PERIODS.items():
            since = None if span is None else now - span
            chosen = {
                k: [c for c in v if since is None or c.signal_at >= since] for k, v in cases.items()
            }
            out[f"period:{name}"] = {
                "from": min((c.signal_at for v in chosen.values() for c in v), default=None),
                "until": now,
                "strategies": period(chosen, name),
            }
        out["deep"] = deep(cases, groups)
        planned = looks(cases, groups, starts, taken, now, missing) if settled else []
        for look in planned:
            taken.setdefault(look.hypothesis, {})[look.name] = look.verdict
        stages = _forward(cases, starts, taken)
        for strategy in ("A", "B", "C"):
            variant = rules.STRATEGIES[strategy]["variant"]
            found = research_stage(validations, variant)
            stages[strategy] = {
                **found,
                "source": research.PROTOCOL,
                "frozen_at": cutoff,
                "horizons_evaluated": len(validations),
            }
        out["stages"] = stages
        out["books"] = {
            "secure": portfolio.books({k: [c for c in v if c.qualified] for k, v in cases.items()}),
            "research": portfolio.books(cases),
        }
        out["rejected"] = _rejected(rejected)
        out["ablation"] = _ablation(priced)
        out["wallets"] = wallets(cases["A"], leads)[:200]
        own_trading = {address: profiles.profile(rows) for address, rows in own.items()}
        for row in out["wallets"]:
            row["profile"] = own_trading.get(row["address"])
        out["profiles"] = [
            {"address": address, **values}
            for address, values in sorted(
                own_trading.items(), key=lambda x: (-x[1]["positions"], x[0])
            )[:200]
        ]
        out["counts"] = {
            "signals": total,
            "evaluated": {k: len(v) for k, v in cases.items()},
            "truncated": any(total[k] > len(v) for k, v in cases.items()),
            "outcomes": dict(
                Counter(execution.primary(c.outcome).status for v in cases.values() for c in v)
            ),
        }
        return out, planned

    found, planned = await asyncio.to_thread(work)
    async with store.begin() as session:
        for look in planned:
            await session.execute(
                insert(s.verdicts).values(
                    hypothesis=look.hypothesis, look=look.name, verdict=look.verdict,
                    until=look.until, document=plain(look.document), judged_at=now,
                )
            )  # fmt: skip
        for name, value in found.items():
            await put(session, name, value, now)
        await _mark(session, now)


async def _mark(session: AsyncSession, now: datetime) -> None:
    value = {"at": now.isoformat(), "rules": rules.VERSION}
    done = await session.execute(
        update(s.state).where(s.state.c.key == KEY).values(value=value, updated_at=now)
    )
    if not done.rowcount:  # type: ignore[attr-defined]
        await session.execute(insert(s.state).values(key=KEY, value=value, updated_at=now))
