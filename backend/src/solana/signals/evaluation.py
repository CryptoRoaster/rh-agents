"""The evaluation over many signals: computed by the run, only read by the pages.

Two samples stand side by side and are never mixed. `secure` holds the cases of
the frozen primary comparison, whose safety was proven before the signal: only it
can qualify a strategy. `research` holds every case in a supported market,
whatever its safety check said: it shows what the raw idea would have made and is
always labelled as such.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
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
        rows = await session.execute(
            select(
                c.key, c.mint, c.signal_at, o.base_at, c.episode, c.lead_group, c.market_class,
                c.phase, c.security, c.state, o.supported, c.sample, c.quality,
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
                    r.lead_group, r.market_class, r.phase, r.security, r.state, r.supported,
                    {"entries": r.entries, "exits": r.exits}, r.sample == "FORWARD",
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
                str(int(at.timestamp()) // rules.EPISODE), r.group, r.market_class, r.phase,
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
        "qualified": sum(1 for c in cases if c.state.startswith(("PAPER", "UNRESOLVED"))),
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


def _forward(cases: Mapping[str, Sequence[Case]], stages: Mapping[str, str]) -> dict[str, Any]:
    """The level of the two hypotheses of this package, from the secure sample alone."""
    out = {}
    for strategy in ("D", "E"):
        own = pick(cases[strategy], "secure")
        ahead = [c for c in own if c.timely]
        behind = [c for c in own if not c.timely]
        development = expectancy.evaluate(expectancy.sample(behind), seed=f"{strategy}:dev")
        forward = expectancy.evaluate(expectancy.sample(ahead), seed=f"{strategy}:forward")
        out[strategy] = {
            "stage": expectancy.stage(
                development, forward, frozen=bool(ahead), before=stages.get(strategy)
            ),
            "development": development["figures"]["positions"],
            "forward": forward["figures"]["positions"],
            "needed": forward["needed"] or development["needed"] or rules.MINIMUMS["positions"],
            "source": rules.hypothesis(strategy)["id"],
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
    for strategy in cases:
        for other in ("RANDOM", "FIRST_SECURE", "M", "A1"):
            found = expectancy.compare(
                cases[strategy], groups.get(other, []), seed=f"{strategy}-{other}"
            )
            out["comparisons"].append({"left": strategy, "right": other, **found})
            if found["status"] == "COMPUTED":
                p_values[f"{strategy}-{other}"] = found["p_not_positive"]
    for left, right in (("D", "B"), ("D", "C"), ("E", "C"), ("A", "B")):
        found = expectancy.compare(cases[left], cases[right], seed=f"{left}-{right}")
        out["comparisons"].append({"left": left, "right": right, **found})
        if found["status"] == "COMPUTED":
            p_values[f"{left}-{right}"] = found["p_not_positive"]
    better = stats.benjamini_hochberg(p_values, rules.FDR_Q)
    for row in out["comparisons"]:
        row["survives_correction"] = f"{row['left']}-{row['right']}" in better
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
    return {
        "total": len(rows),
        "classes": {k: classes.get(k, 0) for k in rejections.CLASSES},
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
    return (await session.execute(select(s.results).where(s.results.c.name == name))).one_or_none()


async def forward_rows(session: AsyncSession) -> tuple[list[Any], datetime | None]:
    """The running forward validation of the research, read and never touched."""
    rv, rp = t.research_validation, t.research_protocols
    rows = await session.execute(
        select(rv).where(rv.c.protocol == research.PROTOCOL).order_by(rv.c.horizon_hours)
    )
    cutoff = await session.scalar(select(rp.c.cutoff_at).where(rp.c.protocol == research.PROTOCOL))
    return list(rows.all()), None if cutoff is None else utc(cutoff)


async def compute(
    store: async_sessionmaker[AsyncSession], source: async_sessionmaker[AsyncSession], *,
    now: datetime,
) -> None:  # fmt: skip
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
        previous = await get(session, "stages")

    def work() -> dict[str, Any]:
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
        before = {k: v["stage"] for k, v in (previous.value if previous else {}).items()}
        stages = _forward(cases, before)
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
            "secure": portfolio.books(
                {
                    k: [c for c in v if c.state.startswith(("PAPER", "UNRESOLVED"))]
                    for k, v in cases.items()
                }
            ),
            "research": portfolio.books(cases),
        }
        out["rejected"] = _rejected(rejected)
        out["ablation"] = _ablation(priced)
        out["wallets"] = wallets(cases["A"], leads)[:200]
        found = {address: profiles.profile(rows) for address, rows in own.items()}
        for row in out["wallets"]:
            row["profile"] = found.get(row["address"])
        out["profiles"] = [
            {"address": address, **values}
            for address, values in sorted(found.items(), key=lambda x: (-x[1]["positions"], x[0]))[
                :200
            ]
        ]
        out["counts"] = {
            "signals": total,
            "evaluated": {k: len(v) for k, v in cases.items()},
            "truncated": any(total[k] > len(v) for k, v in cases.items()),
            "outcomes": dict(
                Counter(execution.primary(c.outcome).status for v in cases.values() for c in v)
            ),
        }
        return out

    found = await asyncio.to_thread(work)
    async with store.begin() as session:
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
