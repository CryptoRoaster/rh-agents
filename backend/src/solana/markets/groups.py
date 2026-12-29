"""Wallets that repeatedly act together count once. Pure.

The groups come from the existing relation hints (statistical, never a proof of
common control). Merging them is the cautious choice for every count that would
otherwise read as independent agreement.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

# Kinds that say "these addresses acted together". CREATOR_SELF_TRADE names one wallet.
# and CREATOR_EARLY_REPEAT a hypothesis about buyers of one creator: neither is merged.
JOINT_KINDS: Final = ("SAME_SLOT_BUYS", "SAME_SLOT_SELLS", "DIRECT_FUNDING", "SHARED_FUNDER")


def clusters(groups: Iterable[Sequence[str]]) -> dict[str, str]:
    """address -> representative of its merged group."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for members in groups:
        for other in members[1:]:
            a, b = find(members[0]), find(other)
            if a != b:
                parent[max(a, b)] = min(a, b)
    return {address: find(address) for address in list(parent)}


def independent(addresses: Iterable[str], merged: Mapping[str, str]) -> int:
    return len({merged.get(a, a) for a in addresses})


def present(addresses: Iterable[str], hints: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The hint groups of which at least two members traded here."""
    here = set(addresses)
    found = []
    for hint in hints:
        inside = sorted(here & set(hint["members"]))
        if len(inside) >= 2:
            found.append(
                {
                    "hint_key": hint["hint_key"],
                    "kind": hint["kind"],
                    "category": hint["category"],
                    "size": len(hint["members"]),
                    "here": inside,
                    "strength": hint["strength"],
                    "counter": hint["counter"],
                    "last_seen_at": hint["last_seen_at"],
                }
            )
    return sorted(found, key=lambda g: (-len(g["here"]), g["hint_key"]))
