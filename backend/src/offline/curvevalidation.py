"""The curve model on recorded data: development set and held-out validation, kept apart.

`market.curve_model_check` v2 was developed on LIVE04's trades: the v1 check
failed 64 of 184, every failure on a curve our reads mark `is_mayhem_mode`, and
on the *observed* pre-state those trades executed exactly on the constant
product. That is the development set, and its numbers describe how the model
was built, not how well it holds.

The hypothesis it produced makes predictions about data it was not built on:

- a STANDARD curve keeps `virtual quote x virtual token` at its initial value
  (`initial_virtual_quote_reserves x 1 073 000 000 000 000`) until it completes;
- a MAYHEM_MODE curve moves its virtual quote reserves beyond its trades, so
  its reads leave that product.

The **held-out** set is every decoded curve read of a launch with no recorded
trade (none of their states entered the development set), in any bundle,
plus whole bundles of other runs (LIVE02/LIVE03). Complete curves (reserves
emptied at migration) and reads without the initial quote reserves (older
decoder) are counted apart, never dropped silently. The tolerance is the
model's own (`market.TOLERANCE`); nothing was tuned on the held-out set.

Output: aggregates only (counts, shares, worst deviations), no addresses,
written owner-only outside the repository like the cohort comparison.
"""

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from src.offline import market, store
from src.offline.boundary import network_locked
from src.offline.cohorts import digest
from src.offline.contract import Bundle, BundleRefused, Launch, load
from src.offline.pointintime import Index, KnowledgeMode

RULES_VERSION: Final = "offline-curve-validation-v1"
# pump.fun's initial virtual token reserves (the global default); restated here
# because the offline side may not import src.solana, pinned by a test against
# `src.solana.quality.INITIAL_VIRTUAL_TOKEN_RESERVES`.
INITIAL_VIRTUAL_TOKEN: Final = Decimal(1_073_000_000_000_000)


class ValidationRefused(ValueError):
    """An input that cannot be validated as asked."""


def _decimal(value: Any) -> Decimal | None:
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _traded(launch: Launch) -> bool:
    return any(item.kind == "TRADE" for item in launch.observations)


def development(bundle: Bundle) -> dict[str, Any]:
    """Every recorded trade, checked at the end of its launch's record (STRICT)."""
    index = Index(bundle)
    results: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    v1_failures: Counter[str] = Counter()
    factors: list[Decimal] = []
    for launch in bundle.launches:
        if not _traded(launch):
            continue
        at = max(item.known_at for item in launch.observations) + timedelta(seconds=1)
        view = index.view(launch, at, KnowledgeMode.STRICT)
        variant = market.curve_variant(view)["variant"]
        for row in market.trade_checks(view):
            results[f"{variant}:{row['result']}"] += 1
            own = row.get("own_fields_relative_k_change")
            if own is None or Decimal(own) > market.TOLERANCE:
                v1_failures[variant] += 1
            if row.get("adjustment_per_quote_moved") is not None:
                factors.append(Decimal(row["adjustment_per_quote_moved"]))
        statuses[f"{variant}:{market.curve_model_check(view)['status']}"] += 1
    return {
        "role": "DEVELOPMENT (the hypothesis was formed on these trades)",
        "trades": sum(results.values()),
        "trades_by_variant_and_result": dict(sorted(results.items())),
        "v1_own_field_failures_by_variant": dict(sorted(v1_failures.items())),
        "launch_status_by_variant": dict(sorted(statuses.items())),
        "adjusted_trades": len(factors),
        "adjustment_per_quote_moved_range": None
        if not factors
        else [str(min(factors)), str(max(factors))],
    }


def holdout(bundle: Bundle, *, exclude_traded: bool) -> dict[str, Any]:
    """Curve reads against the initial product, by variant: the held-out prediction."""
    by: dict[str, Counter[str]] = {}
    worst: dict[str, Decimal] = {}
    launches: dict[str, set[str]] = {}
    off: dict[str, set[str]] = {}
    for launch in bundle.launches:
        if exclude_traded and _traded(launch):
            continue
        for item in launch.observations:
            if item.kind != "CURVE_READ" or item.status != "DECODED":
                continue
            facts = item.facts
            flag = facts.get("is_mayhem_mode")
            variant = (
                market.VARIANT_UNKNOWN
                if not isinstance(flag, bool)
                else market.VARIANT_MAYHEM
                if flag
                else market.VARIANT_STANDARD
            )
            counts = by.setdefault(variant, Counter())
            quote = _decimal(facts.get("virtual_quote_reserves"))
            token = _decimal(facts.get("virtual_token_reserves"))
            initial = _decimal(facts.get("initial_virtual_quote_reserves"))
            if facts.get("complete") is True:
                counts["COMPLETE_EXCLUDED"] += 1
                continue
            if quote is None or token is None or not initial:
                counts["NO_INITIAL_RESERVES_EXCLUDED"] += 1
                continue
            deviation = abs(quote * token / (initial * INITIAL_VIRTUAL_TOKEN) - 1)
            launches.setdefault(variant, set()).add(launch.launch_id)
            if deviation <= market.TOLERANCE:
                counts["KEEPS_INITIAL_PRODUCT"] += 1
            else:
                counts["LEAVES_INITIAL_PRODUCT"] += 1
                off.setdefault(variant, set()).add(launch.launch_id)
                worst[variant] = max(worst.get(variant, Decimal(0)), deviation)
    report: dict[str, Any] = {}
    for variant, counts in sorted(by.items()):
        judged = counts["KEEPS_INITIAL_PRODUCT"] + counts["LEAVES_INITIAL_PRODUCT"]
        report[variant] = {
            **dict(sorted(counts.items())),
            "reads_judged": judged,
            "share_keeping": None
            if not judged
            else str(
                (Decimal(counts["KEEPS_INITIAL_PRODUCT"]) / judged).quantize(Decimal("0.0001"))
            ),
            "launches_judged": len(launches.get(variant, ())),
            "launches_with_a_read_leaving": len(off.get(variant, ())),
            "worst_relative_deviation": None if variant not in worst else f"{worst[variant]:.3e}",
        }
    return {
        "role": "HELD_OUT (no state of these launches entered the development set)"
        if exclude_traded
        else "HELD_OUT (another run: the whole bundle)",
        "launches_excluded_as_traded": sum(1 for item in bundle.launches if _traded(item))
        if exclude_traded
        else 0,
        "by_variant": report,
        "prediction": "STANDARD keeps the initial product; MAYHEM_MODE leaves it",
    }


def validate(development_bundle: Bundle, others: Sequence[Bundle] = ()) -> dict[str, Any]:
    content: dict[str, Any] = {
        "rules": RULES_VERSION,
        "model_rules": market.CURVE_MODEL_RULES,
        "tolerance": str(market.TOLERANCE),
        "initial_virtual_token_reserves": str(INITIAL_VIRTUAL_TOKEN),
        "development_bundle": development_bundle.content_sha256,
        "development": development(development_bundle),
        "holdout_same_run": holdout(development_bundle, exclude_traded=True),
        "holdout_other_runs": [
            {"bundle": other.content_sha256, **holdout(other, exclude_traded=False)}
            for other in others
        ],
        "label": "aggregates only; the mechanism of the reserve adjustment is not modelled",
    }
    return {**content, "content_sha256": digest(content)}


def save(out: Path, result: dict[str, Any]) -> Path:
    """Write one validation, owner-only, never inside the repository; idempotent."""
    target = store.root(out)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = target / f"curve-validation-{result['content_sha256'][:12]}.json"
    if path.exists():
        stored = json.loads(path.read_text())
        if stored.get("content_sha256") != result["content_sha256"]:
            raise ValidationRefused(f"{path} exists with other content")
        return path
    stamped = {**result, "written_at": datetime.now(UTC).isoformat()}
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(json.dumps(stamped, indent=2, sort_keys=True) + "\n")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curve model: development and held-out checks")
    parser.add_argument("--bundle", required=True, help="the bundle the model was developed on")
    parser.add_argument("--holdout", action="append", default=[], help="further bundles")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        with network_locked():
            result = validate(load(Path(args.bundle)), [load(Path(p)) for p in args.holdout])
            path = save(Path(args.out), result)
    except (BundleRefused, store.StoreRefused, ValidationRefused) as error:
        print(f"CURVE_VALIDATION_REFUSED: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"path": str(path), "content_sha256": result["content_sha256"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
