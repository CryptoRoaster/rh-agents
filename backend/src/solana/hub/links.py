"""What belongs to one market or one wallet across the areas, by address only.

A symbol names nothing: many tokens carry the same one. Every link is the mint, the
wallet's address or the signal's key.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from sqlalchemy import case, func, select

from src.solana.hub.parts import (
    SUPPLEMENT_SECONDS,
    Sessions,
    given,
    iso,
    part,
    ready,
    tally,
    together,
)
from src.solana.markets import sql as m
from src.solana.markets import views as market_views
from src.solana.signals import agents, rules
from src.solana.signals import sql as s
from src.solana.signals import views as signal_views
from src.solana.signals.views import NotAvailable
from src.solana.wallets import sql as t

SHOWN: Final = 20
FILTERS: Final = {
    "all": "Alle", "persistent": "Dauerhaft aktiv", "liquid": "Liquidität ab 250.000 USD",
    "open": "Prüfung offen",
}  # fmt: skip
SORTS: Final = ("signals", "newest", "score", "wallets")


def _parts(values: list[str], size: int = 1_000) -> list[list[str]]:
    return [values[n : n + size] for n in range(0, len(values), size)]


async def _wallets_of(
    store: Sessions, own: tuple[Any, ...], mints: list[str] | None
) -> dict[str, tuple[int, int]]:
    """Wallets and groups per market; of all markets when `mints` is None."""
    c, w = s.current.c, s.signal_wallets.c
    query = (
        select(c.mint, func.count(func.distinct(w.address)), func.count(func.distinct(w["group"])))
        .join(s.signal_wallets, w.key == c.key)
        .where(*own)
        .group_by(c.mint)
    )
    async with store() as session:
        rows = await session.execute(query if mints is None else query.where(c.mint.in_(mints)))
        return {mint: (int(n), int(g)) for mint, n, g in rows}


async def signal_markets(
    source: Sessions | None, store: Sessions | None, *, chosen: str, q: str, sort: str,
    limit: int, offset: int, now: datetime,
) -> dict[str, Any]:  # fmt: skip
    """The markets that ever had a signal candidate, apart from the whole stock."""

    async def found() -> dict[str, Any]:
        store_ = await ready(store)
        c, k = s.current.c, m.markets.c
        own = (c.rules_version == rules.VERSION, c.is_fixture.is_(False))
        text = q.strip().lower()
        figures = (
            select(
                c.mint, func.count().label("signals"), func.max(c.signal_at).label("newest"),
                func.max(c.score).label("score"), func.max(c.symbol).label("symbol"),
                tally(c.qualified.is_(True)).label("qualified"),
            )
            .where(*own)
            .group_by(c.mint)
        )  # fmt: skip
        # Without a filter or a search the database orders and cuts; only those need all.
        plain = chosen == "all" and not text and sort != "wallets"
        async with store_() as session:
            minted = select(c.mint).where(*own).group_by(c.mint).subquery()
            stock = int(await session.scalar(select(func.count()).select_from(minted)) or 0)
            if plain:
                by = {
                    "score": func.coalesce(func.max(c.score), 0), "signals": func.count(),
                }.get(sort, func.max(c.signal_at))  # fmt: skip
                figures = figures.order_by(by.desc(), c.mint.desc()).limit(limit).offset(offset)
            rows = {r.mint: r for r in await session.execute(figures)}
        mints = sorted(rows)
        names: dict[str, tuple[Any, ...]] = {}
        passed: set[str] = set(mints)

        async def described() -> dict[str, Any]:
            """The names to search, the markets a filter lets through, and whether any
            market has a value in USD: without one that filter can select nothing."""
            chosen_: set[str] = set()
            async with given(source)() as session:
                missing = await market_views.ready(session)
                if missing is not None:
                    raise NotAvailable(str(missing["reason"]))
                priced = await session.scalar(
                    select(k.mint)
                    .where(k.chain == rules.CHAIN, k.liquidity_usd.is_not(None))
                    .limit(1)
                )
                for part_ in _parts(mints) if not plain else []:
                    if text:
                        for r in await session.execute(
                            select(k.mint, k.symbol, k.name).where(
                                k.chain == rules.CHAIN, k.mint.in_(part_)
                            )
                        ):
                            names[r.mint] = (r.symbol, r.name)
                    if chosen != "all":
                        query = market_views.Filter(scope="all", **MARKET_FILTER[chosen])
                        found = await session.execute(
                            select(k.mint).where(
                                *market_views.conditions(query, now), k.mint.in_(part_)
                            )
                        )
                        chosen_ |= set(found.scalars())
            return {"passed": chosen_, "usd_known": priced is not None}

        # The list is the signal store's. Without the market figures it is still true;
        # a filter on them is not.
        stock_ = await part(described(), seconds=SUPPLEMENT_SECONDS)
        if chosen != "all":
            if not stock_["available"]:
                raise NotAvailable(stock_["reason"])
            passed = stock_["passed"]
        usd_known = stock_.get("usd_known")

        def hit(mint: str) -> bool:
            known = (rows[mint].symbol, *names.get(mint, ()))
            return mint.lower().startswith(text) or any(text in str(x or "").lower() for x in known)

        kept = [x for x in mints if x in passed and (not text or hit(x))]
        # What is not needed to choose and to order is read for the shown page only.
        wallets = await _wallets_of(store_, own, None) if sort == "wallets" else {}

        def order(mint: str) -> Any:
            row = rows[mint]
            if sort == "wallets":
                return wallets.get(mint, (0, 0))[0]
            if sort == "score":
                return row.score or 0
            return row.signals if sort == "signals" else row.newest

        kept.sort(key=lambda x: (order(x), x), reverse=True)
        page = kept if plain else kept[offset : offset + limit]
        if sort != "wallets":
            wallets = await _wallets_of(store_, own, page)
        strategies: dict[str, dict[str, int]] = {}
        async with store_() as session:
            for mint, strategy, n in await session.execute(
                select(c.mint, c.strategy, func.count())
                .where(*own, c.mint.in_(page))
                .group_by(c.mint, c.strategy)
            ):
                strategies.setdefault(mint, {})[strategy] = int(n)

        async def shown() -> dict[str, Any]:
            async with given(source)() as session:
                rows = await session.execute(
                    select(*market_views.LIST_COLUMNS).where(
                        k.chain == rules.CHAIN, k.mint.in_(page)
                    )
                )
                return {"facts": {r.mint: market_views.row_of(r, now) for r in rows}}

        if stock_["available"]:
            stock_ = await part(shown(), seconds=SUPPLEMENT_SECONDS)
        facts: dict[str, Any] = stock_.get("facts", {})
        return {
            "total": stock if plain else len(kept), "signal_markets": stock,
            "limit": limit, "offset": offset, "filter": chosen, "filters": FILTERS,
            "market_missing": stock_.get("reason"), "usd_known": usd_known,
            "items": [
                {
                    "mint": x, "symbol": (facts.get(x) or {}).get("symbol") or rows[x].symbol,
                    "signals": int(rows[x].signals), "qualified": int(rows[x].qualified),
                    "newest_at": iso(rows[x].newest), "best_score": rows[x].score,
                    "strategies": dict(sorted(strategies.get(x, {}).items())),
                    "wallets": wallets.get(x, (0, 0))[0], "groups": wallets.get(x, (0, 0))[1],
                    "market": facts.get(x),
                }
                for x in page
            ],
        }  # fmt: skip

    return await part(found())


MARKET_FILTER: Final[dict[str, dict[str, Any]]] = {
    "persistent": {"quick": "persistent"},
    "liquid": {"liquidity": "ge250k"},
    "open": {"check": "OPEN"},
}


async def _signals_where(store: Sessions, condition: Any) -> dict[str, Any]:
    c = s.current.c
    own = (c.rules_version == rules.VERSION, condition)
    async with store() as session:
        rows = await session.execute(
            select(s.current).where(*own).order_by(c.signal_at.desc(), c.key).limit(SHOWN)
        )
        items = [signal_views.item(r) for r in rows]
        by: dict[str, dict[str, int]] = {}
        for strategy, state, n in await session.execute(
            select(c.strategy, c.state, func.count()).where(*own).group_by(c.strategy, c.state)
        ):
            by.setdefault(strategy, {})[state] = int(n)
        qualified = await session.scalar(
            select(func.count()).select_from(s.current).where(*own, c.qualified.is_(True))
        )
        mints = await session.scalar(select(func.count(func.distinct(c.mint))).where(*own))
    return {
        "total": sum(n for x in by.values() for n in x.values()), "by": dict(sorted(by.items())),
        "qualified": qualified or 0, "markets": mints or 0, "items": items,
    }  # fmt: skip


async def market(
    source: Sessions | None, store: Sessions | None, mint: str, *, now: datetime
) -> dict[str, Any]:
    async def signals() -> dict[str, Any]:
        own = await ready(store)
        found = await _signals_where(own, s.current.c.mint == mint)
        w, c = s.signal_wallets.c, s.current.c
        async with own() as session:
            rows = await session.execute(
                select(w.address, func.count(func.distinct(w.key)).label("n"))
                .join(s.current, c.key == w.key)
                .where(c.mint == mint, c.rules_version == rules.VERSION)
                .group_by(w.address)
                .order_by(func.count(func.distinct(w.key)).desc(), w.address)
                .limit(50)
            )
            wallets = [{"address": r.address, "signals": int(r.n)} for r in rows]
        return {**found, "wallets": wallets}

    return {"mint": mint, "signals": await part(signals())}


async def wallet(
    source: Sessions | None, store: Sessions | None, address: str, *, now: datetime
) -> dict[str, Any]:
    async def signals() -> dict[str, Any]:
        w = s.signal_wallets.c
        keys = select(w.key).where(w.address == address)
        return await _signals_where(await ready(store), s.current.c.key.in_(keys))

    async def markets() -> dict[str, Any]:
        tr, k = t.trades.c, m.markets.c
        async with given(source)() as session:
            rows = (
                await session.execute(
                    select(
                        tr.mint, func.count().label("trades"),
                        func.sum(case((tr.side == "BUY", 1), else_=0)).label("buys"),
                        func.sum(case((tr.side == "SELL", 1), else_=0)).label("sells"),
                        func.min(tr.event_time).label("first"),
                        func.max(tr.event_time).label("last"),
                    )
                    .where(tr.wallet == address, tr.is_fixture.is_(False))
                    .group_by(tr.mint)
                    .order_by(func.max(tr.event_time).desc())
                )
            ).all()  # fmt: skip
            shown = rows[:SHOWN]
            names = {
                r.mint: r.symbol
                for r in await session.execute(
                    select(k.mint, k.symbol).where(k.mint.in_([r.mint for r in shown]))
                )
            }
        return {
            "total": len(rows),
            "items": [
                {
                    "mint": r.mint, "symbol": names.get(r.mint), "trades": int(r.trades),
                    "buys": int(r.buys), "sells": int(r.sells), "first_at": iso(r.first),
                    "last_at": iso(r.last),
                }
                for r in shown
            ],
        }  # fmt: skip

    async def relations() -> dict[str, Any]:
        rh, rm = t.relation_hints.c, t.relation_members.c
        async with given(source)() as session:
            rows = await session.execute(
                select(t.relation_hints).join(t.relation_members, rm.hint_key == rh.hint_key)
                .where(rm.address == address, rh.current.is_(True))
                .order_by(rh.member_count.desc(), rh.hint_key)
                .limit(SHOWN)
            )  # fmt: skip
            return {"items": [_hint(r) for r in rows]}

    return {
        "address": address,
        **await together(signals=signals(), markets=markets(), relations=relations()),
    }  # fmt: skip


def _hint(r: Any) -> dict[str, Any]:
    evidence = dict(r.evidence or {})
    return {
        "key": r.hint_key, "kind": r.kind, "category": r.category,
        "members": sorted(str(x) for x in r.members), "member_count": r.member_count,
        "strength": r.strength, "rule": evidence.get("rule"), "mints": evidence.get("mints") or [],
        "counter": r.counter, "first_seen_at": iso(r.first_seen_at),
        "last_seen_at": iso(r.last_seen_at), "current": r.current,
    }  # fmt: skip


async def groups(source: Sessions | None, store: Sessions | None) -> dict[str, Any]:
    """The largest group of wallets that repeatedly bought in the same slots, how it
    grew, and what the signals they are in were worth with and without them."""

    async def found() -> dict[str, Any]:
        rh, a = t.relation_hints.c, t.wallet_activity.c
        async with given(source)() as session:
            newest = (
                await session.execute(
                    select(t.relation_hints)
                    .where(rh.kind == "SAME_SLOT_BUYS", rh.current.is_(True))
                    .order_by(rh.member_count.desc(), rh.hint_key).limit(1)
                )
            ).one_or_none()  # fmt: skip
            if newest is None:
                return {"group": None, "members": [], "history": []}
            own = set(newest.members)
            history = [
                r
                for r in await session.execute(
                    select(rh.members, rh.member_count, rh.first_seen_at, rh.last_seen_at,
                           rh.strength)
                    .where(rh.kind == "SAME_SLOT_BUYS").order_by(rh.first_seen_at)
                )
                if len(own & set(r.members)) >= 3
            ]  # fmt: skip
            activity = {
                r.address: r
                for r in await session.execute(
                    select(a.address, a.trades, a.buys, a.sells, a.mints, a.first_trade_at,
                           a.last_trade_at).where(a.address.in_(own))
                )
            }  # fmt: skip

        async def signals() -> dict[str, Any]:
            w = s.signal_wallets.c
            async with (await ready(store))() as session:
                rows = await session.execute(
                    select(w.address, func.count()).where(w.address.in_(own)).group_by(w.address)
                )
                return {"counts": {x: int(n) for x, n in rows}}

        said = await part(signals(), seconds=SUPPLEMENT_SECONDS)
        counts, reason = said.get("counts", {}), said.get("reason")
        return {
            "group": _hint(newest),
            "members": [
                {
                    "address": x,
                    "trades": None if x not in activity else activity[x].trades,
                    "buys": None if x not in activity else activity[x].buys,
                    "sells": None if x not in activity else activity[x].sells,
                    "markets": None if x not in activity else activity[x].mints,
                    "last_trade_at": None if x not in activity else iso(activity[x].last_trade_at),
                    "signals": counts.get(x, 0) if reason is None else None,
                }
                for x in sorted(own)
            ],
            "history": [
                {
                    "members": r.member_count, "shared": len(own & set(r.members)),
                    "first_seen_at": iso(r.first_seen_at), "last_seen_at": iso(r.last_seen_at),
                    "markets": r.strength,
                }
                for r in history
            ],
            "signals_missing": reason,
        }  # fmt: skip

    return await part(found())


async def protocol(store: Sessions | None, *, limit: int) -> dict[str, Any]:
    """What each role said about the newest decisions, as stored with them."""

    async def found() -> dict[str, Any]:
        c, d = s.current.c, s.decisions.c
        async with (await ready(store))() as session:
            newest = (
                await session.execute(
                    select(s.current)
                    .where(c.rules_version == rules.VERSION)
                    .order_by(c.signal_at.desc(), c.key)
                    .limit(limit)
                )
            ).all()
            said: dict[str, Any] = {}
            for r in await session.execute(
                select(d.key, d.document["agents"].label("agents"), d.recorded_at)
                .where(d.key.in_([x.key for x in newest]))
                .order_by(d.seq)
            ):
                said[r.key] = r
        return {
            "register": agents.TASKS, "verdicts": agents.VERDICTS,
            "items": [
                {
                    "signal": signal_views.item(x),
                    "recorded_at": iso(said[x.key].recorded_at) if x.key in said else None,
                    "agents": (said[x.key].agents or []) if x.key in said else [],
                }
                for x in newest
            ],
        }  # fmt: skip

    return await part(found())
