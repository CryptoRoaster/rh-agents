"""How a wallet trades: entry, sizing and exit features, and evidenced behaviour profiles.

Features come from the wallet's positions and the recorded market of each mint
(`market.MintMarket`). A market feature before an entry (buyers, buy and sell
pressure, volume, the price path) is MEASURED only where the reserve chain
proves that every trade of the window was recorded; otherwise it is UNKNOWN
for that entry and the entry does not count for a profile.

The token age at entry is measured against the creation time the discovery
recorded (`wi_discovery_markets.first_seen_at`, the receipt of the creation
message: a few seconds late at most). A profile is named only when enough
entries carry the feature (`MIN_ENTRIES`) and its share reaches the rule's
threshold; each profile names its rule, its count and its share. Several
profiles per wallet are allowed; none is a judgement.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Any, Final

from src.solana.wallets.analytics.market import MintMarket, price_mcap
from src.solana.wallets.analytics.metrics import closed_of, ratio
from src.solana.wallets.performance import Position

RULES_VERSION: Final = "wi-behaviour-v1"
MIN_ENTRIES: Final = 5
PRE_WINDOW: Final = timedelta(seconds=60)
PATH_WINDOW: Final = timedelta(seconds=300)
POST_CHECK_SECONDS: Final = 120  # entries after an initial market and safety check
EARLY_SECONDS: Final = 30
SCALP_SECONDS: Final = 60
LONG_HOLD_SECONDS: Final = 3600
AUTOMATED_HOLD_SECONDS: Final = 2

PROFILE_RULES: Final = {
    "EARLY_LAUNCH": f"Median-Tokenalter beim Einstieg höchstens {EARLY_SECONDS} s",
    "POST_CHECK_ENTRY": (
        f"mindestens 60 % der Einstiege bei einem Tokenalter ab {POST_CHECK_SECONDS} s (nach "
        "einer ersten Markt- und Sicherheitsprüfung)"
    ),
    "MOMENTUM": (
        "mindestens 50 % der Einstiege nach Nettokäufen und mindestens 10 % Kursanstieg in den "
        "60 s davor"
    ),
    "BREAKOUT": (
        "mindestens 40 % der Einstiege auf neuem Hoch der letzten 300 s (nach mindestens 20 % "
        "Anstieg)"
    ),
    "PULLBACK": (
        "mindestens 40 % der Einstiege mindestens 15 % unter dem 300-s-Hoch (nach mindestens "
        "30 % Anstieg)"
    ),
    "SCALPING": f"Median-Haltedauer geschlossener Positionen höchstens {SCALP_SECONDS} s",
    "STAGED_ENTRY": "mindestens 40 % der Positionen mit zwei oder mehr Käufen aufgebaut",
    "LONGER_HOLD": f"Median-Haltedauer geschlossener Positionen mindestens {LONG_HOLD_SECONDS} s",
    "CREATOR_RELATED": "belegte Beziehung zu einem Creator",
    "AUTOMATED_PATTERN": (
        f"Bot-Merkmale im Register oder Median-Haltedauer höchstens {AUTOMATED_HOLD_SECONDS} s"
    ),
}


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _entry_features(position: Position, market: MintMarket | None) -> dict[str, Any]:
    first = next((e for e in position.events if e.side == "BUY"), None)
    if first is None:
        return {"known": False}
    at = _utc(first.at)
    feature: dict[str, Any] = {"known": True, "at": at, "lamports": first.lamports}
    if first.reserves is not None:
        vq, vt, rq, _ = first.reserves
        feature["entry_mcap_sol"] = float(price_mcap(vq, vt))
        feature["entry_sol_in_curve"] = round(rq / 1e9, 3)
        feature["entry_price"] = Decimal(vq) / Decimal(vt)
    if market is None:
        return feature
    if market.launched_at is not None:
        feature["token_age_seconds"] = max(0.0, (at - _utc(market.launched_at)).total_seconds())
    # trades strictly before the wallet's own first buy
    start = at - PRE_WINDOW
    if market.window_proven(start, at):
        before = [
            t
            for t in market.trades_between(start, at)
            if t.wallet != "" and t.signature != first.signature
        ]
        buys = [t for t in before if t.side == "BUY"]
        sells = [t for t in before if t.side == "SELL"]
        buy_volume = sum(t.quote_amount for t in buys)
        sell_volume = sum(t.quote_amount for t in sells)
        feature.update(
            pre_known=True,
            pre_buys=len(buys),
            pre_sells=len(sells),
            pre_buyers=len({t.wallet for t in buys}),
            pre_volume_sol=round((buy_volume + sell_volume) / 1e9, 4),
            pre_net_buy_sol=round((buy_volume - sell_volume) / 1e9, 4),
        )
        if before and "entry_price" in feature:
            state, _ = market.state_at(start)
            if state is not None and state.price > 0:
                change = feature["entry_price"] / state.price - 1
                feature["pre_price_change"] = float(round(change, 4))
                feature["momentum"] = buy_volume > sell_volume and change >= Decimal("0.10")
    else:
        feature["pre_known"] = False
    path_start = at - PATH_WINDOW
    if "entry_price" in feature and market.window_proven(path_start, at):
        prices = [
            Decimal(t.vq) / Decimal(t.vt)
            for t in market.trades_between(path_start, at)
            if t.signature != first.signature
        ]
        state, _ = market.state_at(path_start)
        if state is not None and prices:
            base = state.price
            high = max(prices)
            entry = feature["entry_price"]
            feature["path_known"] = True
            feature["breakout"] = high >= base * Decimal("1.2") and entry >= high * Decimal("0.98")
            feature["pullback"] = high >= base * Decimal("1.3") and entry <= high * Decimal("0.85")
    # buyers before the entry since launch: complete only when the chain runs from the start
    if market.launched_at is not None and market.window_proven(_utc(market.launched_at), at):
        feature["buyers_since_launch"] = len(
            {
                t.wallet
                for t in market.trades_between(_utc(market.launched_at), at)
                if t.side == "BUY"
            }
        )
    return feature


def _adverse_excursion(position: Position, market: MintMarket | None) -> float | None:
    """Lowest recorded price during the position relative to its first buy price
    (recorded trades only: a lower bound of the true drawdown)."""
    first = next((e for e in position.events if e.side == "BUY"), None)
    if market is None or first is None or first.reserves is None or position.closed_at is None:
        return None
    entry = Decimal(first.reserves[0]) / Decimal(first.reserves[1])
    inside = market.trades_between(_utc(first.at), _utc(position.closed_at))
    if not inside:
        return None
    low = min(Decimal(t.vq) / Decimal(t.vt) for t in inside)
    return float(round(low / entry - 1, 4))


def _share(count: int, total: int) -> float | None:
    return round(count / total, 4) if total else None


def behaviour(
    positions: Sequence[Position],
    markets: Mapping[str, MintMarket],
    *,
    bot_flags: Sequence[str] = (),
    relation_kinds: Sequence[str] = (),
) -> dict[str, Any]:
    entries = [(p, _entry_features(p, markets.get(p.mint))) for p in positions]
    entries = [(p, f) for p, f in entries if f.get("known")]
    closed = closed_of(positions)
    holds = [h for p in closed if (h := p.hold_seconds) is not None]
    ages = [f["token_age_seconds"] for _, f in entries if "token_age_seconds" in f]
    pre = [f for _, f in entries if f.get("pre_known")]
    path = [f for _, f in entries if f.get("path_known")]
    staged = sum(1 for p, _ in entries if p.buys >= 2)
    partial = sum(1 for p in closed if p.sells >= 2)
    per_mint = Counter(p.mint for p, _ in entries)
    reentries = sum(count - 1 for count in per_mint.values() if count > 1)
    sizes = [f["lamports"] for _, f in entries]
    # averaging up or down: later buys of a position against its first buy price
    up = down = 0
    for p, _ in entries:
        buys = [e for e in p.events if e.side == "BUY" and e.reserves is not None]
        if len(buys) >= 2:
            first_price = Decimal(buys[0].reserves[0]) / Decimal(buys[0].reserves[1])  # type: ignore[index]
            for later in buys[1:]:
                price = Decimal(later.reserves[0]) / Decimal(later.reserves[1])  # type: ignore[index]
                if price > first_price:
                    up += 1
                else:
                    down += 1
    multiples: list[float] = []
    for p in closed:
        if p.cost:
            multiples.append(round((p.proceeds / p.cost), 4))
    losing = [round(p.proceeds / p.cost - 1, 4) for p in closed if p.cost and (p.pnl or 0) <= 0]
    excursions = [
        x for p in closed if (x := _adverse_excursion(p, markets.get(p.mint))) is not None
    ]
    held_through = sum(
        1
        for p in closed
        if (x := _adverse_excursion(p, markets.get(p.mint))) is not None
        and x <= -0.3
        and (p.pnl or 0) > 0
    )
    hours = Counter(_utc(f["at"]).hour for _, f in entries)
    top_hours = sum(count for _, count in hours.most_common(4))
    amm_trades = sum(1 for p in positions for e in p.events if e.curve_kind == "PUMP_AMM")

    features = {
        "entries": len(entries),
        "token_age_seconds": _distribution(ages),
        "entry_mcap_sol": _distribution(
            [f["entry_mcap_sol"] for _, f in entries if "entry_mcap_sol" in f]
        ),
        "entry_sol_in_curve": _distribution(
            [f["entry_sol_in_curve"] for _, f in entries if "entry_sol_in_curve" in f]
        ),
        "pre_entry": {
            "entries_with_proven_window": len(pre),
            "window_seconds": int(PRE_WINDOW.total_seconds()),
            "buys": _distribution([f["pre_buys"] for f in pre]),
            "sells": _distribution([f["pre_sells"] for f in pre]),
            "other_buyers": _distribution([f["pre_buyers"] for f in pre]),
            "volume_sol": _distribution([f["pre_volume_sol"] for f in pre]),
            "net_buy_sol": _distribution([f["pre_net_buy_sol"] for f in pre]),
            "price_change": _distribution(
                [f["pre_price_change"] for f in pre if "pre_price_change" in f]
            ),
        },
        "buyers_since_launch": _distribution(
            [f["buyers_since_launch"] for _, f in entries if "buyers_since_launch" in f]
        ),
        "position_size_sol": _distribution([s / 1e9 for s in sizes]),
        "staged_entries": {"positions": staged, "share": _share(staged, len(entries))},
        "averaging": {"buys_above_first_price": up, "buys_below_first_price": down},
        "partial_exits": {"closed_positions": partial, "share": _share(partial, len(closed))},
        "take_profit_multiple": _distribution(multiples),
        "losing_exit_return": _distribution(losing),
        "reentries": reentries,
        "adverse_excursion": {
            **_distribution(excursions),
            "held_through_30pct_drop_and_won": held_through,
            "basis": "lowest recorded price during the position (a lower bound of the true low)",
        },
        "time_of_day": {
            "entries_by_utc_hour": {str(h): c for h, c in sorted(hours.items())},
            "top4_hours_share": _share(top_hours, len(entries)),
        },
        "migration": {"pump_amm_trades": amm_trades},
        "holding_seconds": _distribution(holds),
    }

    profiles: list[dict[str, Any]] = []

    def add(name: str, count: int, total: int, threshold: float | None, value: Any = None) -> None:
        share = _share(count, total)
        ok = total >= MIN_ENTRIES and (threshold is None or (share or 0) >= threshold)
        if ok:
            profiles.append(
                {
                    "profile": name,
                    "rule": PROFILE_RULES[name],
                    "evidence": {"count": count, "of": total, "share": share, "value": value},
                    "kind": "MEASURED",
                }
            )

    if len(ages) >= MIN_ENTRIES and median(ages) <= EARLY_SECONDS:
        add("EARLY_LAUNCH", sum(1 for a in ages if a <= 60), len(ages), None, median(ages))
    add("POST_CHECK_ENTRY", sum(1 for a in ages if a >= POST_CHECK_SECONDS), len(ages), 0.6)
    momentum = [f for f in pre if "momentum" in f]
    add("MOMENTUM", sum(1 for f in momentum if f["momentum"]), len(momentum), 0.5)
    add("BREAKOUT", sum(1 for f in path if f["breakout"]), len(path), 0.4)
    add("PULLBACK", sum(1 for f in path if f["pullback"]), len(path), 0.4)
    if len(holds) >= MIN_ENTRIES and median(holds) <= SCALP_SECONDS:
        add("SCALPING", len(holds), len(holds), None, median(holds))
    add("STAGED_ENTRY", staged, len(entries), 0.4)
    if len(holds) >= MIN_ENTRIES and median(holds) >= LONG_HOLD_SECONDS:
        add("LONGER_HOLD", len(holds), len(holds), None, median(holds))
    creator = [k for k in relation_kinds if k.startswith("CREATOR_")]
    if creator:
        profiles.append(
            {
                "profile": "CREATOR_RELATED",
                "rule": PROFILE_RULES["CREATOR_RELATED"],
                "evidence": {"relations": sorted(set(creator))},
                "kind": "MEASURED",
            }
        )
    automated = list(bot_flags)
    if holds and len(holds) >= MIN_ENTRIES and median(holds) <= AUTOMATED_HOLD_SECONDS:
        automated.append(f"MEDIAN_HOLD_<=_{AUTOMATED_HOLD_SECONDS}S")
    if automated:
        profiles.append(
            {
                "profile": "AUTOMATED_PATTERN",
                "rule": PROFILE_RULES["AUTOMATED_PATTERN"],
                "evidence": {"flags": sorted(set(automated))},
                "kind": "MEASURED",
            }
        )
    return {
        "rules_version": RULES_VERSION,
        "features": features,
        "profiles": profiles,
        "profile_rules": PROFILE_RULES,
        "min_entries": MIN_ENTRIES,
        "post_check_share": _share(sum(1 for a in ages if a >= POST_CHECK_SECONDS), len(ages)),
        "median_token_age_seconds": median(ages) if ages else None,
    }


def _distribution(values: Sequence[float | int]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "median": None, "p25": None, "p75": None}
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "median": ordered[len(ordered) // 2] if len(ordered) % 2 else median(ordered),
        "p25": ordered[len(ordered) // 4],
        "p75": ordered[(3 * len(ordered)) // 4],
    }


__all__ = ["MIN_ENTRIES", "PROFILE_RULES", "RULES_VERSION", "behaviour", "ratio"]
