"""Rug Intelligence V1: explainable anomaly signals from stored evidence only.

A signal is an observation worth a human look, never a verdict: there is no
rug classification, no probability and no score here. Every signal names its
origin (which stored rows), its basis (MEASURED on chain, PROVIDER_STATED,
DERIVED from stored values) and the limit of what it can say. Levels order the
review work only:

- CONTEXT: background that is not suspicious by itself (e.g. MAYHEM mode);
- WATCH: unusual, worth watching;
- REVIEW: worth a manual review of the evidence.

MAYHEM mode, missing data and provider errors are never fraud evidence; refused
provider messages are stream findings, not token behaviour. Thresholds are
fixed V1 parameters (`THRESHOLDS`), listed with every response.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID

from src.solana.discovery.store import LaunchRecord
from src.solana.intelligence.dataset import ClaimRow, Dataset, FindingRow, SampleRow, Snapshot

RULES_VERSION: Final = "rug-v1"
LEVELS: Final = ("REVIEW", "WATCH", "CONTEXT")

THRESHOLDS: Final[dict[str, Decimal]] = {
    "creator_launches_watch": Decimal(3),
    "initial_buy_share_watch": Decimal("0.20"),
    "initial_buy_share_review": Decimal("0.50"),
    "holder_top10_share_watch": Decimal("0.30"),
    "holder_top10_share_review": Decimal("0.50"),
    "price_drop_watch": Decimal("-0.50"),
    "price_drop_review": Decimal("-0.80"),
    "shared_funder_creators": Decimal(2),
}


@dataclass(frozen=True)
class Rule:
    code: str
    scope: str  # LAUNCH (a stored launch) or STREAM (refused or deviating provider messages)
    basis: str
    origin: str
    limit: str
    levels: str

    def as_json(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "scope": self.scope,
            "basis": self.basis,
            "origin": self.origin,
            "limit": self.limit,
            "levels": self.levels,
        }


CATALOG: Final = (
    Rule(
        "SERIAL_CREATOR",
        "LAUNCH",
        "PROVIDER_STATED",
        "creator of the provider's create message (solana_provider_claims), counted over "
        "every stored launch",
        "Launch services and bots create many tokens; repeated creation is no misconduct, "
        "so this signal never asks for a review on its own.",
        "WATCH from 3 launches",
    ),
    Rule(
        "LARGE_CREATOR_INITIAL_BUY",
        "LAUNCH",
        "PROVIDER_STATED",
        "initialBuy of the create message against the mint supply read on chain",
        "Provider-stated UI units, not verified on chain; says nothing about later sales.",
        "WATCH from 20 % of supply, REVIEW from 50 %",
    ),
    Rule(
        "HOLDER_CONCENTRATION",
        "LAUNCH",
        "MEASURED",
        "getTokenLargestAccounts read (HOLDERS snapshot), bonding curve excluded",
        "Only the ≤ 20 largest accounts at one read; owners (pools, programs, services) "
        "are not told apart; holders change after the read.",
        "WATCH from 30 % in the top 10, REVIEW from 50 %",
    ),
    Rule(
        "ACTIVE_AUTHORITY",
        "LAUNCH",
        "MEASURED",
        "mint account read (MINT snapshot): mint or freeze authority still set",
        "An authority can be set for legitimate reasons; its use is not observed.",
        "REVIEW",
    ),
    Rule(
        "RESTRICTIVE_EXTENSION",
        "LAUNCH",
        "MEASURED",
        "mint account read: restrictive or unknown Token-2022 extensions",
        "Extensions are facts of the mint; their effect on holders is not assessed.",
        "REVIEW (restrictive), WATCH (unknown)",
    ),
    Rule(
        "PRICE_DROP_OBSERVED",
        "LAUNCH",
        "MEASURED",
        "comparable outcome window (solana_outcome_quality): curve price change",
        "Observed curve price, not a realisable result; the cause of a drop is unknown.",
        "WATCH from -50 %, REVIEW from -80 %",
    ),
    Rule(
        "SHARED_FUNDING_SOURCE",
        "LAUNCH",
        "MEASURED",
        "wallet memory: proven funding edges (wi_edges) into the creator of this launch "
        "from a source that also funded another creator",
        "Partial coverage: only analysed wallets have edges; exchanges and services fund "
        "many wallets. Absence of an edge is UNKNOWN, not independence.",
        "WATCH from 2 funded creators",
    ),
    Rule(
        "CLAIM_NOT_CONFIRMED",
        "LAUNCH",
        "MEASURED",
        "signature finality (solana_signature_finality) or UNVERIFIED_ON_CHAIN flag",
        "Data quality, not token behaviour: a dropped or unconfirmed claim may be a "
        "provider or timing effect.",
        "CONTEXT",
    ),
    Rule(
        "MAYHEM_MODE",
        "LAUNCH",
        "MEASURED",
        "bonding-curve account read (launch quality)",
        "A launch mode of the program, not a fraud indicator; shown as context only.",
        "CONTEXT",
    ),
    Rule(
        "CURVE_NOT_DERIVED_FROM_MINT",
        "STREAM",
        "PROVIDER_STATED",
        "refused create messages (run stats, bounded diagnostic samples)",
        "Refused, never stored as a launch; the cause is undetermined (provider format, "
        "program variant or a malformed message).",
        "WATCH",
    ),
    Rule(
        "NEW_TOKEN_WITHOUT_BONDING_CURVE",
        "STREAM",
        "PROVIDER_STATED",
        "refused create messages without a bonding-curve key",
        "A provider message shape, not token behaviour.",
        "WATCH",
    ),
    Rule(
        "FOREIGN_POOL",
        "STREAM",
        "PROVIDER_STATED",
        "messages for another pool than pump.fun",
        "Out of scope by design; no statement about those tokens.",
        "CONTEXT",
    ),
    Rule(
        "PROVIDER_SCHEMA_DEVIATION",
        "STREAM",
        "PROVIDER_STATED",
        "schema findings per run (solana_provider_schema_findings)",
        "A provider format change (e.g. a new field), not token behaviour.",
        "CONTEXT",
    ),
)
RULES: Final = {rule.code: rule for rule in CATALOG}


@dataclass
class LaunchSignals:
    record: LaunchRecord
    signals: list[dict[str, Any]] = field(default_factory=list)

    def add(self, code: str, level: str, value: Any, evidence: dict[str, Any]) -> None:
        assert level in LEVELS and code in RULES
        self.signals.append(
            {
                "code": code,
                "level": level,
                "value": value,
                "basis": RULES[code].basis,
                "evidence": evidence,
                "limit": RULES[code].limit,
            }
        )

    def counts(self) -> Counter[str]:
        return Counter(item["level"] for item in self.signals)

    def as_json(self) -> dict[str, Any]:
        counts = self.counts()
        return {
            "launch_id": str(self.record.id),
            "mint": self.record.mint,
            "symbol": self.record.symbol,
            "name": self.record.name,
            "creator": self.record.creator,
            "discovered_at": self.record.first_detected_at.isoformat(),
            "review": counts.get("REVIEW", 0),
            "watch": counts.get("WATCH", 0),
            "context": counts.get("CONTEXT", 0),
            "signals": self.signals,
        }


def _number(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        found = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return found if found.is_finite() else None


def _latest(snapshots: Iterable[Snapshot], kind: str) -> dict[UUID, Snapshot]:
    latest: dict[UUID, Snapshot] = {}
    for item in sorted(snapshots, key=lambda s: s.read_at):
        if item.kind == kind and item.status == "DECODED":
            latest[item.launch_id] = item
    return latest


def _creator(record: LaunchRecord, claim: ClaimRow | None) -> str | None:
    stated = claim.facts.get("creator") if claim is not None else None
    return stated if isinstance(stated, str) and stated else record.creator


def _share(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator <= 0:
        return None
    return (numerator / denominator).quantize(Decimal("0.0001"))


def _level(value: Decimal, watch: Decimal, review: Decimal, *, below: bool = False) -> str | None:
    if below:
        return "REVIEW" if value <= review else "WATCH" if value <= watch else None
    return "REVIEW" if value >= review else "WATCH" if value >= watch else None


def creators(dataset: Dataset, launches: Sequence[LaunchRecord]) -> set[str]:
    """The creator of each launch (provider-stated, else the stored creator)."""
    claims = {c.launch_id: c for c in dataset.claims if c.kind == "NEW_TOKEN" and c.launch_id}
    return {c for r in launches if (c := _creator(r, claims.get(r.id)))}


def launch_signals(
    dataset: Dataset,
    selected: Sequence[LaunchRecord],
    funders: dict[str, list[dict[str, Any]]] | None,
) -> list[LaunchSignals]:
    """Signals for the selected launches; creator history spans every stored launch."""
    claims = {c.launch_id: c for c in dataset.claims if c.kind == "NEW_TOKEN" and c.launch_id}
    creator_launches: Counter[str] = Counter()
    for record in dataset.launches:
        creator = _creator(record, claims.get(record.id))
        if creator:
            creator_launches[creator] += 1
    holders = _latest(dataset.snapshots, "HOLDERS")
    mints = _latest(dataset.snapshots, "MINT")
    windows: dict[UUID, list[dict[str, Any]]] = defaultdict(list)
    for row in dataset.outcome_quality:
        windows[row.launch_id].append({"window_seconds": row.window_seconds, **row.values})
    found: list[LaunchSignals] = []
    for record in selected:
        item = LaunchSignals(record)
        claim = claims.get(record.id)
        creator = _creator(record, claim)
        _creator_signals(item, creator, creator_launches, claim, record)
        _holder_signal(item, holders.get(record.id))
        _mint_signals(item, mints.get(record.id))
        _price_signal(item, windows.get(record.id, []))
        if funders is not None and creator:
            _funding_signal(item, creator, funders)
        finality = dataset.finality.get(record.id)
        if "UNVERIFIED_ON_CHAIN" in record.flags or finality in {"DROPPED", "FAILED"}:
            item.add(
                "CLAIM_NOT_CONFIRMED",
                "CONTEXT",
                finality or "UNVERIFIED_ON_CHAIN",
                {"source": "solana_signature_finality", "status": finality},
            )
        quality = dataset.launch_quality.get(record.id)
        if quality is not None and quality.get("launch_mode") == "MAYHEM":
            item.add(
                "MAYHEM_MODE",
                "CONTEXT",
                "MAYHEM",
                {"source": "solana_launch_quality", "mode_basis": quality.get("mode_basis")},
            )
        found.append(item)
    found.sort(
        key=lambda s: (-s.counts().get("REVIEW", 0), -s.counts().get("WATCH", 0), str(s.record.id))
    )
    return found


def _creator_signals(
    item: LaunchSignals,
    creator: str | None,
    creator_launches: Counter[str],
    claim: ClaimRow | None,
    record: LaunchRecord,
) -> None:
    if creator:
        count = creator_launches[creator]
        if count >= THRESHOLDS["creator_launches_watch"]:
            item.add(
                "SERIAL_CREATOR",
                "WATCH",
                count,
                {"source": "solana_provider_claims", "creator": creator, "launches": count},
            )
    bought = _number(claim.facts.get("initial_buy_tokens")) if claim is not None else None
    supply = (
        Decimal(record.supply_raw) / Decimal(10**record.decimals)
        if record.supply_raw is not None and record.decimals is not None
        else None
    )
    if bought is not None and supply is not None:
        share = _share(bought, supply)
        level = (
            _level(
                share,
                THRESHOLDS["initial_buy_share_watch"],
                THRESHOLDS["initial_buy_share_review"],
            )
            if share is not None
            else None
        )
        if level is not None:
            item.add(
                "LARGE_CREATOR_INITIAL_BUY",
                level,
                str(share),
                {
                    "source": "solana_provider_claims + MINT snapshot",
                    "initial_buy_tokens": str(bought),
                    "supply_tokens": str(supply),
                },
            )


def _holder_signal(item: LaunchSignals, snapshot: Snapshot | None) -> None:
    if snapshot is None:
        return
    top10 = _number(snapshot.facts.get("top10_share_excl_curve"))
    if top10 is None:
        return
    level = _level(
        top10, THRESHOLDS["holder_top10_share_watch"], THRESHOLDS["holder_top10_share_review"]
    )
    if level is not None:
        item.add(
            "HOLDER_CONCENTRATION",
            level,
            str(top10),
            {
                "source": "solana_account_snapshots (HOLDERS)",
                "read_at": snapshot.read_at.isoformat(),
                "accounts_seen": snapshot.facts.get("accounts_seen"),
                "top1_share_excl_curve": snapshot.facts.get("top1_share_excl_curve"),
            },
        )


def _mint_signals(item: LaunchSignals, snapshot: Snapshot | None) -> None:
    if snapshot is None:
        return
    facts = snapshot.facts
    for name in ("mint_authority", "freeze_authority"):
        if facts.get(name):
            item.add(
                "ACTIVE_AUTHORITY",
                "REVIEW",
                name.upper(),
                {
                    "source": "solana_account_snapshots (MINT)",
                    "authority": facts.get(name),
                    "read_at": snapshot.read_at.isoformat(),
                },
            )
    restrictive = [str(x) for x in facts.get("restrictive_extensions") or []]
    unknown = [str(x) for x in facts.get("unknown_extensions") or []]
    if restrictive or unknown:
        item.add(
            "RESTRICTIVE_EXTENSION",
            "REVIEW" if restrictive else "WATCH",
            restrictive or unknown,
            {
                "source": "solana_account_snapshots (MINT)",
                "restrictive": restrictive,
                "unknown": unknown,
            },
        )


def _price_signal(item: LaunchSignals, windows: list[dict[str, Any]]) -> None:
    worst: tuple[Decimal, dict[str, Any]] | None = None
    for window in windows:
        change = _number(window.get("price_change"))
        if not window.get("comparable") or change is None:
            continue
        if worst is None or change < worst[0]:
            worst = (change, window)
    if worst is None:
        return
    level = _level(
        worst[0], THRESHOLDS["price_drop_watch"], THRESHOLDS["price_drop_review"], below=True
    )
    if level is not None:
        item.add(
            "PRICE_DROP_OBSERVED",
            level,
            str(worst[0]),
            {"source": "solana_outcome_quality", "window_seconds": worst[1]["window_seconds"]},
        )


def _funding_signal(
    item: LaunchSignals, creator: str, funders: dict[str, list[dict[str, Any]]]
) -> None:
    shared = [
        edge
        for edge in funders.get(creator, [])
        if int(edge.get("funded_creators", 0)) >= THRESHOLDS["shared_funder_creators"]
    ]
    if shared:
        item.add(
            "SHARED_FUNDING_SOURCE",
            "WATCH",
            len(shared),
            {"source": "wi_edges", "funders": shared[:5]},
        )


def stream_signals(
    run_ids: set[UUID] | None,
    stats: Sequence[dict[str, Any]],
    samples: Sequence[SampleRow],
    findings: Sequence[FindingRow],
) -> list[dict[str, Any]]:
    """Refused or deviating provider messages of the selected runs, with samples."""
    counted: Counter[str] = Counter()
    for item in stats:
        events = item.get("ws_events") or {}
        for code, key in (
            ("CURVE_NOT_DERIVED_FROM_MINT", "curve_not_derived_from_mint"),
            ("NEW_TOKEN_WITHOUT_BONDING_CURVE", "new_token_without_bonding_curve"),
            ("FOREIGN_POOL", "foreign_pool"),
        ):
            counted[code] += int(events.get(key, 0) or 0)
    selected = [s for s in samples if run_ids is None or s.run_id in run_ids]
    deviations = [f for f in findings if run_ids is None or f.run_id in run_ids]
    result = []
    for code, sample_class in (
        ("CURVE_NOT_DERIVED_FROM_MINT", "curve_not_derived_from_mint"),
        ("NEW_TOKEN_WITHOUT_BONDING_CURVE", "new_token_without_bonding_curve"),
        ("FOREIGN_POOL", "foreign_pool"),
    ):
        kept = [s for s in selected if s.event_class == sample_class]
        result.append(
            {
                **RULES[code].as_json(),
                "level": "CONTEXT" if code == "FOREIGN_POOL" else "WATCH",
                "count": counted[code],
                "samples_kept": len(kept),
                "samples": [
                    {
                        "received_at": s.received_at.isoformat(),
                        "mint": s.sample.get("mint"),
                        "symbol": s.sample.get("symbol"),
                        "name": s.sample.get("name"),
                        "cause": s.diagnosis.get("cause"),
                    }
                    for s in kept[-10:]
                ],
            }
        )
    by_finding: dict[str, dict[str, int]] = defaultdict(dict)
    for finding in deviations:
        if finding.finding in {"UNKNOWN_FIELD", "MISSING_FIELD", "TYPE_MISMATCH", "UNKNOWN_TYPE"}:
            current = by_finding[finding.finding].get(finding.subject, 0)
            by_finding[finding.finding][finding.subject] = current + finding.count
    result.append(
        {
            **RULES["PROVIDER_SCHEMA_DEVIATION"].as_json(),
            "level": "CONTEXT",
            "count": sum(sum(v.values()) for v in by_finding.values()),
            "by_finding": {k: dict(sorted(v.items())) for k, v in sorted(by_finding.items())},
            "samples_kept": sum(1 for s in selected if s.event_class == "schema_deviation"),
            "samples": [],
        }
    )
    return result


__all__ = [
    "CATALOG",
    "LEVELS",
    "RULES",
    "RULES_VERSION",
    "THRESHOLDS",
    "LaunchSignals",
    "creators",
    "launch_signals",
    "stream_signals",
]
