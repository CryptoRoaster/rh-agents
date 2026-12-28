"""Relations between traders: checkable hints with their sources and counter-arguments.

Three kinds of statements, never mixed:

- MEASURED: a recorded on-chain fact (a SOL transfer between two traders, a
  common funder in `wi_edges`, a wallet trading a mint it created).
- STATISTICAL: a pattern in the recorded trades that chance explains poorly
  (buys or sales of the same mint in the same slot, repeatedly, across
  distinct mints that were not crowded at that moment).
- HYPOTHESIS: a pattern that suggests a link but has plain other explanations
  (repeated early buys in launches of one creator).

None is a statement about who controls a wallet or about insider trading, and
no real person is named. Shared infrastructure never makes a cluster: only
signing-key traders take part, a funder that funds many wallets (a potential
hub, `graph.HUB_FAN_OUT`) or a labelled service is ignored, and a slot shared
by many buyers of one mint (`CROWDED_SLOT`) proves nothing.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from src.solana.wallets.analytics.market import MintMarket

RULES_VERSION: Final = "wi-relations-v1"
MIN_SHARED_MINTS: Final = 3
CROWDED_SLOT: Final = 4  # more distinct buyers of one mint in one slot: not counted
CREATOR_EARLY_SECONDS: Final = 10
CREATOR_MIN_MINTS: Final = 2
HUB_FAN_OUT: Final = 100
MAX_GROUP: Final = 50

COUNTER: Final = {
    "SAME_SLOT_BUYS": (
        "Käufe im selben Slot entstehen bei beliebten Launches zufällig oder durch denselben "
        "Bot oder dieselbe RPC-Infrastruktur; sie belegen keine gemeinsame Kontrolle."
    ),
    "SAME_SLOT_SELLS": (
        "Verkäufe im selben Slot folgen aus gemeinsamen Ausstiegssignalen (großer Verkauf, "
        "Preismarke) oder gleicher Bot-Infrastruktur; sie belegen keine gemeinsame Kontrolle."
    ),
    "DIRECT_FUNDING": (
        "Eine SOL-Überweisung kann Zahlung, Rückzahlung oder Börsenauszahlung über eine private "
        "Wallet sein; sie belegt keine gemeinsame Kontrolle."
    ),
    "SHARED_FUNDER": (
        "Ein gemeinsamer Geldgeber kann ein Dienst, ein Zahlungsanbieter oder Bekannte sein; die "
        "gemeinsame Quelle allein belegt weder Kontrolle noch Insiderhandel."
    ),
    "CREATOR_SELF_TRADE": (
        "Creator kaufen ihren eigenen Token beim Launch oft selbst; das ist auf der Chain "
        "sichtbar und belegt keine Absicht."
    ),
    "CREATOR_EARLY_REPEAT": (
        "Schnelle Käufer folgen Streams neuer Token und kaufen viele Launches früh; wiederholt "
        "frühe Käufe bei einem Creator können Zufall oder eine Folgestrategie sein."
    ),
}
CATEGORY: Final = {
    "SAME_SLOT_BUYS": "STATISTICAL",
    "SAME_SLOT_SELLS": "STATISTICAL",
    "DIRECT_FUNDING": "MEASURED",
    "SHARED_FUNDER": "MEASURED",
    "CREATOR_SELF_TRADE": "MEASURED",
    "CREATOR_EARLY_REPEAT": "HYPOTHESIS",
}


def hint_key(kind: str, members: Sequence[str]) -> str:
    return hashlib.sha256(f"{kind}|{'|'.join(sorted(members))}".encode()).hexdigest()


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _same_slot(
    markets: Mapping[str, MintMarket], side: str, traders: frozenset[str]
) -> dict[tuple[str, str], set[str]]:
    pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for mint, market in markets.items():
        slots: dict[int, set[str]] = defaultdict(set)
        for trade in market.trades:
            if trade.side == side and trade.wallet in traders:
                slots[trade.slot].add(trade.wallet)
        for wallets in slots.values():
            if 2 <= len(wallets) <= CROWDED_SLOT:
                ordered = sorted(wallets)
                for i, a in enumerate(ordered):
                    for b in ordered[i + 1 :]:
                        pairs[(a, b)].add(mint)
    return pairs


def _groups(pairs: Mapping[tuple[str, str], set[str]]) -> list[set[str]]:
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        parent[find(a)] = find(b)
    groups: dict[str, set[str]] = defaultdict(set)
    for x in parent:
        groups[find(x)].add(x)
    return [g for g in groups.values() if len(g) >= 2]


def relation_hints(
    markets: Mapping[str, MintMarket],
    *,
    traders: frozenset[str],
    edges: Iterable[Mapping[Any, Any]] = (),
    services: frozenset[str] = frozenset(),
    now: datetime,
) -> list[dict[str, Any]]:
    """Every hint over the recorded trades and edges (deterministic, sorted)."""
    hints: list[dict[str, Any]] = []
    for side, kind in (("BUY", "SAME_SLOT_BUYS"), ("SELL", "SAME_SLOT_SELLS")):
        pairs = {
            pair: mints
            for pair, mints in _same_slot(markets, side, traders).items()
            if len(mints) >= MIN_SHARED_MINTS
        }
        for group in _groups(pairs):
            members = sorted(group)[:MAX_GROUP]
            shared = {
                f"{a}|{b}": sorted(m) for (a, b), m in pairs.items() if a in group and b in group
            }
            mints = sorted({m for ms in shared.values() for m in ms})
            hints.append(
                {
                    "kind": kind,
                    "category": CATEGORY[kind],
                    "members": members,
                    "strength": max(len(m) for m in shared.values()),
                    "evidence": {
                        "pairs": len(shared),
                        "distinct_mints": len(mints),
                        "mints": mints[:20],
                        "rule": (
                            f"same slot in >= {MIN_SHARED_MINTS} distinct mints; slots with more "
                            f"than {CROWDED_SLOT} buyers of the mint ignored"
                        ),
                    },
                    "counter": COUNTER[kind],
                }
            )
    # funding: edges between traders and shared funders (hubs and services ignored)
    fan_out: dict[str, set[str]] = defaultdict(set)
    funded: dict[str, set[str]] = defaultdict(set)
    sources: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        src, dst = str(edge["source_address"]), str(edge["target_address"])
        fan_out[src].add(dst)
        if dst in traders:
            funded[src].add(dst)
            sources[f"{src}|{dst}"].add(str(edge.get("signature") or ""))
    for src, targets in sorted(funded.items()):
        if src in services or len(fan_out[src]) > HUB_FAN_OUT:
            continue
        if src in traders:
            for dst in sorted(targets):
                hints.append(
                    {
                        "kind": "DIRECT_FUNDING",
                        "category": "MEASURED",
                        "members": sorted({src, dst}),
                        "strength": len(sources[f"{src}|{dst}"]),
                        "evidence": {
                            "from": src,
                            "to": dst,
                            "signatures": sorted(sources[f"{src}|{dst}"])[:5],
                        },
                        "counter": COUNTER["DIRECT_FUNDING"],
                    }
                )
        if len(targets) >= 2:
            members = sorted(targets)[:MAX_GROUP]
            hints.append(
                {
                    "kind": "SHARED_FUNDER",
                    "category": "MEASURED",
                    "members": members,
                    "strength": len(targets),
                    "evidence": {"funder": src, "funder_fan_out": len(fan_out[src])},
                    "counter": COUNTER["SHARED_FUNDER"],
                }
            )
    # creators
    early: dict[tuple[str, str], set[str]] = defaultdict(set)
    for mint, market in markets.items():
        creator = market.creator
        if not creator:
            continue
        buyers = {t.wallet for t in market.trades if t.side == "BUY"}
        if creator in buyers and creator in traders:
            hints.append(
                {
                    "kind": "CREATOR_SELF_TRADE",
                    "category": "MEASURED",
                    "members": [creator],
                    "strength": 1,
                    "evidence": {"mint": mint, "creator": creator},
                    "counter": COUNTER["CREATOR_SELF_TRADE"],
                }
            )
        if market.launched_at is None:
            continue
        start = _utc(market.launched_at)
        for trade in market.trades:
            if (
                trade.side == "BUY"
                and trade.wallet in traders
                and trade.wallet != creator
                and (_utc(trade.at) - start).total_seconds() <= CREATOR_EARLY_SECONDS
            ):
                early[(trade.wallet, creator)].add(mint)
    for (wallet, creator), early_mints in sorted(early.items()):
        if len(early_mints) >= CREATOR_MIN_MINTS:
            hints.append(
                {
                    "kind": "CREATOR_EARLY_REPEAT",
                    "category": "HYPOTHESIS",
                    "members": [wallet],
                    "strength": len(early_mints),
                    "evidence": {
                        "creator": creator,
                        "mints": sorted(early_mints)[:20],
                        "rule": (
                            f"bought within {CREATOR_EARLY_SECONDS} s of launch in >= "
                            f"{CREATOR_MIN_MINTS} launches of this creator"
                        ),
                    },
                    "counter": COUNTER["CREATOR_EARLY_REPEAT"],
                }
            )
    for hint in hints:
        hint["hint_key"] = hint_key(
            hint["kind"],
            [
                *hint["members"],
                str(
                    hint["evidence"].get("creator")
                    or hint["evidence"].get("mint")
                    or hint["evidence"].get("funder")
                    or ""
                ),
            ],
        )
        hint["rules_version"] = RULES_VERSION
        hint["seen_at"] = now.isoformat()
    unique = {h["hint_key"]: h for h in hints}
    return sorted(unique.values(), key=lambda h: (h["kind"], -h["strength"], h["hint_key"]))


def by_wallet(hints: Iterable[Mapping[Any, Any]]) -> dict[str, list[Mapping[Any, Any]]]:
    found: dict[str, list[Mapping[Any, Any]]] = defaultdict(list)
    for hint in hints:
        for member in hint["members"]:
            found[member].append(hint)
    return found


__all__ = ["CATEGORY", "COUNTER", "RULES_VERSION", "by_wallet", "hint_key", "relation_hints"]
