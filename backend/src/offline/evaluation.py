"""Later outcomes, read only after the decisions are sealed, and only described.

`evaluate` takes the sealed decision protocol's head hash and refuses without
it, so no outcome can reach a decision: the replay never sees this section, and
this module never writes a decision. For each decision only windows that were
still ahead of it (`due_at > decision_at`) are read; a window already elapsed at
the decision instant is excluded rather than counted as a "result".

The figures are the observer's curve price changes, labelled by the observer
itself as "not a realisable trading result". Windows without a stored quality
entry are reported as UNASSESSED, never as comparable.

Which windows feed the figures (evaluation version 2): every MEASURED window
whose quality is not NOT_COMPARABLE, so COMPARABLE and UNASSESSED together —
version 1 did the same but described the result as "comparable windows".
Since version 2 each row also carries the two groups separately
(`by_quality.COMPARABLE`, `by_quality.UNASSESSED`): an UNASSESSED window was
never checked for comparability and is not evidence of it. Nothing here is a hit
rate, a return or a profitability claim: there was no trade, so there is none.
"""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from statistics import median, quantiles
from typing import Any, Final

from src.offline.contract import Bundle, Outcome

WINDOWS: Final = (300, 900, 1800)
EVALUATION_VERSION: Final = 2
# The qualities whose price changes are described; NOT_COMPARABLE never is.
DESCRIBED: Final = ("COMPARABLE", "UNASSESSED")
DROP_WATCH: Final = Decimal("-0.50")  # rug-v1 price-drop watch threshold
LABEL: Final = (
    "Descriptive only: observed bonding-curve price change after each decision, "
    "not a realisable trading result (fees, slippage, own price impact, latency and "
    "exit liquidity excluded). No trade was made or simulated."
)


class NotSealed(RuntimeError):
    """Outcomes may only be joined to a sealed decision protocol."""


def _change(outcome: Outcome) -> Decimal | None:
    raw = (outcome.measurement or {}).get("price_change")
    try:
        return None if raw is None else Decimal(str(raw))
    except InvalidOperation:
        return None


def _quality(outcome: Outcome) -> str:
    if outcome.quality is None:
        return "UNASSESSED"
    return "COMPARABLE" if outcome.quality.get("comparable") is True else "NOT_COMPARABLE"


def _describe(changes: list[Decimal]) -> dict[str, Any]:
    """Samples, median, quartiles and drops of already sorted changes."""
    out: dict[str, Any] = {
        "samples": len(changes),
        "median": None,
        "quartiles": None,
        "drops_at_or_below_watch": None,
    }
    if changes:
        out["median"] = str(median(changes))
        if len(changes) >= 4:
            q = quantiles(changes, n=4)
            out["quartiles"] = [str(q[0]), str(q[2])]
        out["drops_at_or_below_watch"] = sum(1 for item in changes if item <= DROP_WATCH)
    return out


def evaluate(
    bundle: Bundle, records: list[dict[str, Any]], *, sealed_head: str | None
) -> dict[str, Any]:
    if not sealed_head or len(sealed_head) != 64:
        raise NotSealed("Seal the decision protocol before reading outcomes")
    by_launch: dict[str, dict[int, Outcome]] = defaultdict(dict)
    for window_outcome in bundle.outcomes:
        by_launch[window_outcome.launch_id][window_outcome.window_seconds] = window_outcome
    groups: dict[tuple[str, str, int], dict[str, Any]] = {}
    for record in records:
        decided = datetime.fromisoformat(record["decision_at"])
        for window in WINDOWS:
            key = (str(int(record["offset_seconds"])), record["disposition"], window)
            group = groups.setdefault(
                key,
                {
                    "decisions": 0,
                    "elapsed_before_decision": 0,
                    "status": defaultdict(int),
                    "quality": defaultdict(int),
                    "changes": {quality: [] for quality in DESCRIBED},
                },
            )
            group["decisions"] += 1
            outcome = by_launch.get(record["launch_id"], {}).get(window)
            if outcome is None:
                group["status"]["NO_WINDOW"] += 1
                continue
            if outcome.due_at <= decided:
                group["elapsed_before_decision"] += 1
                continue
            group["status"][outcome.status] += 1
            if outcome.status != "MEASURED":
                continue
            quality = _quality(outcome)
            group["quality"][quality] += 1
            change = _change(outcome)
            if change is not None and quality in DESCRIBED:
                group["changes"][quality].append(change)
    rows = []
    for (offset, disposition, window), group in sorted(
        groups.items(), key=lambda kv: (float(kv[0][0]), kv[0][1], kv[0][2])
    ):
        split: dict[str, list[Decimal]] = group.pop("changes")
        changes: list[Decimal] = sorted(item for quality in DESCRIBED for item in split[quality])
        row = {
            "offset_seconds": int(offset),
            "disposition": disposition,
            "window_seconds": window,
            "decisions": group["decisions"],
            "elapsed_before_decision": group["elapsed_before_decision"],
            "status": dict(sorted(group["status"].items())),
            "quality": dict(sorted(group["quality"].items())),
            "price_change_samples": len(changes),
            "price_change_median": None,
            "price_change_quartiles": None,
            "drops_at_or_below_watch": None,
            "by_quality": {quality: _describe(sorted(split[quality])) for quality in DESCRIBED},
        }
        row.update(
            {f"price_change_{k}": v for k, v in _describe(changes).items() if k != "samples"}
        )
        row["drops_at_or_below_watch"] = row.pop("price_change_drops_at_or_below_watch")
        rows.append(row)
    return {
        "label": LABEL,
        "evaluation_version": EVALUATION_VERSION,
        "sealed_decisions_head": sealed_head,
        "windows_seconds": list(WINDOWS),
        "price_basis": (
            "observer curve price (SOL per token); price_change_* pool COMPARABLE and "
            "UNASSESSED windows, by_quality reports each alone; NOT_COMPARABLE excluded"
        ),
        "drop_watch_threshold": str(DROP_WATCH),
        "rows": rows,
    }
