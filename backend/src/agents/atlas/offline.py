"""ATLAS offline: Solana contract, holder and creator evidence, point-in-time.

The three integrity domains of `OnchainPayload` are filled from what this
system had measured by the decision instant, and nothing is inferred beyond it:

- contract: our mint read. PASS only when mint and freeze authority are both
  revoked (null) and no restrictive or unrecognised token extension is present;
  FAIL when an authority is live or a restrictive extension exists; UNKNOWN
  when the mint was not read yet, not found, or the read is older than the
  ATLAS snapshot validity.
- holders: our holder read (largest accounts, bonding curve excluded). PASS when
  a decoded read exists within the snapshot validity; the concentration limit is
  SENTINEL's, not ATLAS's (`ATLAS_POLICY_V2.max_top10_concentration` is None),
  so the measured share travels as a fact for SENTINEL.
- dev wallet: the ORIGIN domain. `ATLAS_POLICY_V2` does not require it, and the
  live ATLAS then reports PASS unless a violation was measured
  (`handler.domain_verdicts`); this does the same and says so
  (`origin_required: false`). What could not be established about the creator
  (no completed history analysis: the wallet memory holds partial histories
  only) and the watch signals (serial creation, shared funders, a large
  provider-stated initial buy; rug-v1 watch thresholds) are recorded as codes,
  never as a FAIL and never as a fraud label.

An UNKNOWN domain makes the payload INSUFFICIENT, which the workflow treats as an
unusable safety-critical input: the case blocks rather than proceeding.

Since v2 ATLAS also reports, point-in-time (`src.offline.evidence`): the holder
series (concentration at detection, change, direction), the creator's direct
and indirect funders (EVIDENCED edges) and what they suggest (HYPOTHESIS, e.g.
a shared funder), with the history coverage stated (UNKNOWN / PARTIAL /
COMPLETE, never a full history it does not have), and rug-v2 watch codes from
trade flow and holders. These are cautions and detail only: no domain verdict
rule changed, so no case can pass or fail on the new evidence alone.
"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Final, Literal

from src.agents.atlas.models import AtlasDomain
from src.agents.atlas.policy import ATLAS_POLICY_V2
from src.offline import evidence as depth
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "atlas.solana-integrity-offline-v2"
SNAPSHOT_VALIDITY: Final = ATLAS_POLICY_V2.snapshot_validity
# rug-v1 watch thresholds (src/solana/intelligence/rug.py), restated here because
# this side may not import src.solana; tests/offline pin them against drift.
CREATOR_LAUNCHES_WATCH: Final = 3
INITIAL_BUY_SHARE_WATCH: Final = Decimal("0.20")
SHARED_FUNDER_CREATORS_WATCH: Final = 2
# rug-v2 (src/solana/evidence/rugdepth.py), restated and pinned the same way.
TOP10_RISE_WATCH: Final = Decimal("0.10")
CREATOR_SELL_REVIEW: Final = 1
COMPLETE_HISTORY: Final = frozenset({"COMPLETE", "HISTORY_COMPLETE"})
ORIGIN_REQUIRED: Final = AtlasDomain.ORIGIN in ATLAS_POLICY_V2.required_domains

Domain = Literal["PASS", "FAIL", "UNKNOWN"]


def _decimal(value: object) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except InvalidOperation:
        return None


def _fresh(view: CaseView, age: timedelta) -> bool:
    return timedelta(0) <= age <= SNAPSHOT_VALIDITY


def assess(view: CaseView) -> AgentFinding:
    gaps: list[str] = []
    blockers: list[str] = []
    cautions: list[str] = []
    evidence = []

    contract: Domain = "UNKNOWN"
    mint = view.latest("MINT_READ")
    if mint is None:
        gaps.append("MINT_NOT_READ_YET")
    elif mint.status != "DECODED":
        gaps.append(f"MINT_{mint.status}")
        evidence.append(ref(mint))
    elif not _fresh(view, view.age(mint)):
        gaps.append("MINT_READ_STALE")
        evidence.append(ref(mint))
    else:
        evidence.append(ref(mint))
        facts = mint.facts
        live = [
            name for name in ("mint_authority", "freeze_authority") if facts.get(name) is not None
        ]
        restrictive = list(facts.get("restrictive_extensions") or [])
        unknown = list(facts.get("unknown_extensions") or [])
        blockers.extend(f"{name.upper()}_PRESENT" for name in live)
        blockers.extend("RESTRICTIVE_EXTENSION_PRESENT" for _ in restrictive[:1])
        if live or restrictive:
            contract = "FAIL"
        elif unknown:
            gaps.append("UNRECOGNISED_TOKEN_EXTENSION")
        else:
            contract = "PASS"

    holders: Domain = "UNKNOWN"
    top10: Decimal | None = None
    holder = view.latest("HOLDER_READ")
    if holder is None:
        gaps.append("HOLDERS_NOT_READ_YET")
    elif holder.status != "DECODED" or not _fresh(view, view.age(holder)):
        gaps.append("HOLDER_READ_STALE" if holder.status == "DECODED" else "HOLDER_READ_FAILED")
        evidence.append(ref(holder))
    else:
        evidence.append(ref(holder))
        top10 = _decimal(holder.facts.get("top10_share_excl_curve"))
        if top10 is None:
            gaps.append("HOLDER_SHARE_MISSING")
        else:
            holders = "PASS"
            if holder.facts.get("creator_among_top") is True:
                cautions.append("CREATOR_AMONG_TOP_HOLDERS")

    dev: Domain = "UNKNOWN"
    if view.creator is None:
        gaps.append("CREATOR_NOT_KNOWN_YET")
    else:
        if view.prior_creator_launches + 1 >= CREATOR_LAUNCHES_WATCH:
            cautions.append("SERIAL_CREATOR_WATCH")
        if any(
            count >= SHARED_FUNDER_CREATORS_WATCH - 1 for _, count in view.funding.shared_funders
        ):
            cautions.append("SHARED_FUNDER_WATCH")
        claim = view.latest("NEW_TOKEN_CLAIM")
        if claim is not None:
            bought = _decimal(claim.facts.get("initial_buy_tokens"))
            curve = view.latest("CURVE_READ")
            supply = None if curve is None else _decimal(curve.facts.get("token_total_supply"))
            mint_decimals = None if mint is None else mint.facts.get("decimals")
            if bought is not None and supply and isinstance(mint_decimals, int):
                share = bought / (supply / (Decimal(10) ** mint_decimals))
                if share >= INITIAL_BUY_SHARE_WATCH:
                    cautions.append("CREATOR_INITIAL_BUY_SHARE_WATCH")
        if not view.funding.wallet_memory_available:
            gaps.append("WALLET_MEMORY_NOT_EXPORTED")
        elif view.funding.checkpoint is None:
            gaps.append("CREATOR_HISTORY_NOT_ANALYSED")
        elif (view.funding.checkpoint.coverage or "") not in COMPLETE_HISTORY:
            gaps.append(f"CREATOR_{view.funding.checkpoint.coverage or 'COVERAGE_UNKNOWN'}")
        elif not cautions:
            dev = "PASS"
    if dev == "UNKNOWN" and not ORIGIN_REQUIRED:
        dev = "PASS"  # not required by policy: no measured violation, as live

    series = depth.holder_series(view)
    links = depth.creator_links(view)
    flow = depth.trade_flow(view, creator=None if view.creator is None else view.creator.address)
    change = _decimal(series.get("top10_change"))
    if change is not None and change >= TOP10_RISE_WATCH:
        cautions.append("HOLDER_CONCENTRATION_RISING_WATCH")
    if flow.get("available") and int(flow.get("creator_sells") or 0) >= CREATOR_SELL_REVIEW:
        cautions.append("CREATOR_SOLD_EARLY_REVIEW")

    domains = (holders, dev, contract)
    verdict = (
        "BLOCKED" if "FAIL" in domains else "INSUFFICIENT_DATA" if "UNKNOWN" in domains else "CLEAR"
    )
    observed = [item.known_at for item in (mint, holder) if item is not None]
    return AgentFinding(
        role="ATLAS",
        capability=CAPABILITY,
        verdict=verdict,
        reason_codes=tuple(dict.fromkeys(blockers + cautions)),
        data_gaps=tuple(dict.fromkeys(gaps)),
        evidence=tuple(evidence),
        in_workflow_path=True,
        model="NONE",
        detail={
            "holder_integrity": holders,
            "dev_wallet_integrity": dev,
            "contract_integrity": contract,
            "top10_share_excl_curve": None if top10 is None else str(top10),
            "holder_scope": None if holder is None else holder.facts.get("scope"),
            "creator_basis": None if view.creator is None else view.creator.basis,
            "prior_creator_launches": view.prior_creator_launches,
            "funding_edges_admitted": len(view.funding.incoming),
            "knowledge_mode": view.mode.value,
            "origin_required": ORIGIN_REQUIRED,
            "observed_from": None if not observed else min(observed).isoformat(),
            "observed_to": None if not observed else max(observed).isoformat(),
            "holder_series": series,
            "creator_links": links,
        },
    )
