"""Risk and manipulation hints of one market, each with its evidence and its counterargument. Pure.

Nothing here says who a wallet belongs to and nothing says "fraud": an
indicator is a measured pattern, how certain it is, and what harmless
explanation it has. A figure that was not measured is UNKNOWN, never harmless.
The existing security verdict is used as it is; it only ever gets older.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from src.solana.markets import rules
from src.solana.markets.activity import Trade

NONE: Final = "NONE"
HINT: Final = "HINT"
STRONG: Final = "STRONG"
UNKNOWN: Final = "UNKNOWN"

MIN_TRADES: Final = 10  # fewer trades carry no pattern
ROUND_TRIP_SECONDS: Final = 60
ROUND_TRIP_TOLERANCE: Final = 0.02
EQUAL_AMOUNT_MIN: Final = 5

# What the token itself allows. Unread, nothing about its risk can be called "none".
CRITICAL: Final = frozenset({"MINT_AUTHORITY", "FREEZE_AUTHORITY", "EXTENSIONS"})

NAMES: Final[dict[str, str]] = {
    "MINT_AUTHORITY": "Mint-Berechtigung",
    "FREEZE_AUTHORITY": "Einfrier-Berechtigung",
    "EXTENSIONS": "Token-Erweiterungen",
    "HOLDER_CONCENTRATION": "Konzentration der größten Halter",
    "CREATOR_SHARE": "Anteil des Creators",
    "CREATOR_SALES": "Verkäufe des Creators",
    "LIQUIDITY_DROP": "Rückgang der Liquidität",
    "POOL_SPREAD": "Verteilung auf Pools",
    "EQUAL_AMOUNTS": "Gleiche Handelsgrößen",
    "ROUND_TRIPS": "Kauf und Verkauf derselben Menge in kurzer Zeit",
    "TOP_WALLET_SHARE": "Volumenanteil des größten Wallets",
    "VOLUME_BURST": "Volumen in wenigen Intervallen",
    "JOINT_GROUP": "Wiederholt gleichzeitig handelnde Wallets",
    "AUTOMATED_SHARE": "Automatisiert wirkende Wallets",
    "TURNOVER": "Volumen im Verhältnis zur Liquidität",
}
COUNTER: Final[dict[str, str]] = {
    "MINT_AUTHORITY": "Manche Projekte behalten die Berechtigung aus technischen Gründen.",
    "FREEZE_AUTHORITY": "Regulierte Token behalten sie absichtlich.",
    "EXTENSIONS": "Metadaten-Erweiterungen sind üblich und schränken nichts ein.",
    "HOLDER_CONCENTRATION": "Große Konten können Börsen, Pools oder Programme sein.",
    "CREATOR_SHARE": "Ein kleiner Eigenbestand ist üblich.",
    "CREATOR_SALES": "Ein Verkauf belegt keine Absicht, den Markt zu verlassen.",
    "LIQUIDITY_DROP": "In einer Kurve sinkt die Reserve bei jedem gewöhnlichen Verkauf.",
    "POOL_SPREAD": "Mehrere Pools sind bei etablierten Token normal.",
    "EQUAL_AMOUNTS": "Oberflächen bieten feste Beträge an; viele Nutzer wählen dieselben.",
    "ROUND_TRIPS": "Schnelle Händler und Arbitrage kaufen und verkaufen ohne Täuschungsabsicht.",
    "TOP_WALLET_SHARE": "Bei wenig Handel dominiert schnell ein einzelnes Wallet.",
    "VOLUME_BURST": "Nachrichten bündeln Handel auch ohne Zutun Einzelner.",
    "JOINT_GROUP": "Gleicher Bot oder gleiche Infrastruktur erklärt denselben Slot ebenfalls.",
    "AUTOMATED_SHARE": "Automatisierung ist auf Solana verbreitet und für sich kein Mangel.",
    "TURNOVER": "Hoher Umschlag entsteht auch bei echtem Interesse.",
}


@dataclass(frozen=True)
class Security:
    verdict: str  # PASS / FAIL / UNKNOWN, as the existing rules judged it
    known_at: datetime
    reasons: Sequence[str]
    facts: Mapping[str, Any]
    source_key: str = ""


def security_status(reading: Security | None, as_of: datetime) -> dict[str, Any]:
    """The verdict as it counts at `as_of`: a PASS expires, a FAIL stays."""
    if reading is None or reading.known_at > as_of:
        return {"status": "UNKNOWN", "reason": "NOT_CHECKED", "known_at": None, "valid": False}
    age = (as_of - reading.known_at).total_seconds()
    status, reason = reading.verdict, None
    if reading.verdict == "PASS" and age > rules.SECURITY_MAX_AGE:
        status, reason = "UNKNOWN", "EXPIRED"
    elif reading.verdict not in ("PASS", "FAIL"):
        status, reason = "UNKNOWN", "INCOMPLETE"
    return {
        "status": status,
        "reason": reason,
        "known_at": reading.known_at.isoformat(),
        "age_seconds": round(age),
        "valid": status == "PASS",
        "last_verdict": reading.verdict,
        "reasons": list(reading.reasons),
    }


def _item(
    key: str, level: str, value: Any = None, evidence: str = "", **more: Any
) -> dict[str, Any]:
    return {
        "key": key,
        "name": NAMES[key],
        "level": level,
        "value": value,
        "evidence": evidence,
        "counter": COUNTER[key],
        **more,
    }


def _authorities(reading: Security | None) -> list[dict[str, Any]]:
    facts = {} if reading is None else reading.facts
    reasons = () if reading is None else reading.reasons
    read = reading is not None and "MINT_NOT_READ" not in reasons
    found = []
    for key, name in (
        ("MINT_AUTHORITY", "mint_authority"),
        ("FREEZE_AUTHORITY", "freeze_authority"),
    ):
        if not read:
            found.append(_item(key, UNKNOWN, None, "nicht gelesen"))
        elif facts.get(name) is None:
            found.append(_item(key, NONE, "abgegeben", "Mint-Konto gelesen"))
        else:
            found.append(_item(key, STRONG, "vorhanden", "Mint-Konto gelesen"))
    extensions = facts.get("extensions")
    if not read or extensions is None:
        found.append(_item("EXTENSIONS", UNKNOWN, None, "nicht gelesen"))
    else:
        bad = {"RESTRICTIVE_EXTENSION", "UNKNOWN_EXTENSION"} & set(reasons)
        found.append(
            _item("EXTENSIONS", STRONG if bad else NONE, list(extensions), "Mint-Konto gelesen")
        )
    share = facts.get("top10_share_excl_curve")
    if share is None:
        found.append(_item("HOLDER_CONCENTRATION", UNKNOWN, None, "nicht gelesen"))
    else:
        value = float(share)
        failed = "HOLDER_CONCENTRATION" in reasons
        found.append(
            _item(
                "HOLDER_CONCENTRATION",
                STRONG if failed else HINT if value > 0.2 else NONE,
                round(value, 4),
                "Anteil der zehn größten Halter ohne Kurve; höchstens 20 Konten lesbar",
            )
        )
    held = facts.get("creator_held_share")
    if held is None:
        found.append(_item("CREATOR_SHARE", UNKNOWN, None, "nicht gelesen"))
    else:
        value = float(held)
        found.append(
            _item(
                "CREATOR_SHARE",
                STRONG if value > 0.1 else HINT if value > 0.02 else NONE,
                round(value, 4),
                "Bestand des Creators unter den größten Konten",
            )
        )
    return found


def round_trips(trades: Sequence[Trade]) -> tuple[int, float]:
    """Volume share of buys that the same wallet sold again, same size, within a minute."""
    by_wallet: dict[str, list[Trade]] = defaultdict(list)
    for trade in sorted(trades, key=lambda t: (t.at, t.slot, t.signature)):
        by_wallet[trade.trader].append(trade)
    volume = matched = count = 0
    for items in by_wallet.values():
        used: set[int] = set()
        for i, buy in enumerate(items):
            if buy.side != "BUY":
                continue
            for j in range(i + 1, len(items)):
                sale = items[j]
                if (sale.at - buy.at).total_seconds() > ROUND_TRIP_SECONDS:
                    break
                if j in used or sale.side != "SELL" or not buy.tokens:
                    continue
                if abs(sale.tokens - buy.tokens) <= ROUND_TRIP_TOLERANCE * buy.tokens:
                    used.add(j)
                    count += 1
                    matched += buy.quote + sale.quote
                    break
    volume = sum(t.quote for t in trades)
    return count, matched / volume if volume else 0.0


def _patterns(
    trades: Sequence[Trade], creator: str | None, bots: frozenset[str]
) -> list[dict[str, Any]]:
    keys = ("CREATOR_SALES", "EQUAL_AMOUNTS", "ROUND_TRIPS", "TOP_WALLET_SHARE", "AUTOMATED_SHARE")
    if len(trades) < MIN_TRADES:
        note = f"{len(trades)} belegte Trades, mindestens {MIN_TRADES} nötig"
        return [_item(key, UNKNOWN, None, note) for key in keys]
    volume = sum(t.quote for t in trades) or 1
    found = []
    if creator is None:
        found.append(_item("CREATOR_SALES", UNKNOWN, None, "Creator nicht belegt"))
    else:
        sold = [t for t in trades if t.trader == creator and t.side == "SELL"]
        share = sum(t.quote for t in sold) / volume
        found.append(
            _item(
                "CREATOR_SALES",
                STRONG if share > 0.2 else HINT if sold else NONE,
                round(share, 4),
                f"Verkäufe des Creators in den belegten Trades: {len(sold)}",
            )
        )
    amount, times = (
        Counter(t.quote for t in trades if t.side == "BUY").most_common(1)[0]
        if any(t.side == "BUY" for t in trades)
        else (0, 0)
    )
    buys = sum(1 for t in trades if t.side == "BUY") or 1
    wallets = len({t.trader for t in trades if t.side == "BUY" and t.quote == amount})
    equal = times / buys
    found.append(
        _item(
            "EQUAL_AMOUNTS",
            HINT if times >= EQUAL_AMOUNT_MIN and equal >= 0.3 else NONE,
            round(equal, 4),
            f"{times} von {buys} Käufen mit genau demselben Betrag; beteiligte Wallets: {wallets}",
        )
    )
    count, share = round_trips(trades)
    found.append(
        _item(
            "ROUND_TRIPS",
            STRONG if share >= 0.4 else HINT if share >= 0.15 else NONE,
            round(share, 4),
            f"{count} Paare innerhalb von {ROUND_TRIP_SECONDS} Sekunden",
        )
    )
    per_wallet: Counter[str] = Counter()
    for trade in trades:
        per_wallet[trade.trader] += trade.quote
    top, top_volume = per_wallet.most_common(1)[0]
    share = top_volume / volume
    found.append(
        _item(
            "TOP_WALLET_SHARE",
            STRONG if share >= 0.5 else HINT if share >= 0.25 else NONE,
            round(share, 4),
            f"{len(per_wallet)} Wallets in {len(trades)} belegten Trades",
            wallet=top,
        )
    )
    automated = sum(v for w, v in per_wallet.items() if w in bots) / volume
    found.append(
        _item(
            "AUTOMATED_SHARE",
            HINT if automated >= 0.3 else NONE,
            round(automated, 4),
            f"{len(set(per_wallet) & bots)} Wallets mit Automatik-Merkmalen",
        )
    )
    return found


def assess(
    *,
    reading: Security | None,
    trades: Sequence[Trade],  # last 24 h, known by then
    creator: str | None,
    bots: frozenset[str],
    groups: Sequence[Mapping[str, Any]],  # groups.present()
    top3_share: float | None,
    liquidity_drop: float | None,
    pools: int,
    main_pool_share: float | None,
    turnover: float | None,
    on_curve: bool = False,
) -> dict[str, Any]:
    found = _authorities(reading)
    found += _patterns(trades, creator, bots)
    if liquidity_drop is None:
        found.append(_item("LIQUIDITY_DROP", UNKNOWN, None, "weniger als zwei Messungen in 24 h"))
    else:
        found.append(
            _item(
                "LIQUIDITY_DROP",
                # On a curve the reserve falls with every sale; only in a pool does a
                # fall like this mean that someone took liquidity out.
                STRONG
                if liquidity_drop >= 0.6 and not on_curve
                else HINT
                if liquidity_drop >= 0.3
                else NONE,
                round(liquidity_drop, 4),
                "stärkster Rückgang der belegten Reserve in 24 Stunden",
            )
        )
    if pools <= 0:
        found.append(_item("POOL_SPREAD", UNKNOWN, None, "kein Pool belegt"))
    else:
        detail = "" if main_pool_share is None else f", größter {main_pool_share:.0%}"
        found.append(_item("POOL_SPREAD", NONE, pools, f"{pools} bekannte Märkte{detail}"))
    if top3_share is None or len(trades) < MIN_TRADES:
        found.append(_item("VOLUME_BURST", UNKNOWN, top3_share, "zu wenig belegter Handel"))
    else:
        found.append(
            _item(
                "VOLUME_BURST",
                HINT if top3_share >= 0.8 else NONE,
                top3_share,
                "Anteil der drei stärksten 5-Minuten-Intervalle",
            )
        )
    traders = {t.trader for t in trades}
    if not traders:
        found.append(_item("JOINT_GROUP", UNKNOWN, None, "keine belegten Händler"))
    else:
        largest = max((len(g["here"]) for g in groups), default=0)
        share = largest / len(traders)
        volume = sum(t.quote for t in trades) or 1
        inside = {w for g in groups for w in g["here"]}
        weight = sum(t.quote for t in trades if t.trader in inside) / volume
        found.append(
            _item(
                "JOINT_GROUP",
                STRONG if largest >= 3 and weight >= 0.4 else HINT if largest >= 2 else NONE,
                largest,
                f"größte Gruppe {largest} von {len(traders)} Wallets, zusammen "
                f"{weight:.0%} des Volumens; statistischer Hinweis",
                share=round(share, 4),
                volume_share=round(weight, 4),
            )
        )
    if turnover is None:
        found.append(_item("TURNOVER", UNKNOWN, None, "Volumen oder Liquidität nicht belegt"))
    else:
        found.append(
            _item(
                "TURNOVER",
                STRONG if turnover >= 100 else HINT if turnover >= 20 else NONE,
                round(turnover, 2),
                "belegtes 24-Stunden-Volumen geteilt durch die Liquidität",
            )
        )
    behaviour = {"ROUND_TRIPS", "TOP_WALLET_SHARE", "JOINT_GROUP", "TURNOVER", "EQUAL_AMOUNTS"}
    strong = [i["key"] for i in found if i["level"] == STRONG]
    hints = [i["key"] for i in found if i["level"] == HINT]
    unknown = [i["key"] for i in found if i["level"] == UNKNOWN]
    unread = bool(CRITICAL & set(unknown)) or len(unknown) > 8
    level = STRONG if strong else HINT if hints else UNKNOWN if unread else NONE
    return {
        "level": level,
        "strong": strong,
        "hints": hints,
        "unknown": unknown,
        "behaviour_strong": sorted(behaviour & set(strong)),
        "items": found,
    }
