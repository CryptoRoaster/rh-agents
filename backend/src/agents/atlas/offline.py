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

Since v3 the holder reads are a time series (`holder_timeline`): every
admissible read with its schedule offset, top-1 and top-10 share, whether the
creator was among the largest holders, the largest single step between reads
and which scheduled reads were not known yet. The creator's relations are
classed (`relations`): EVIDENCED direct and two-hop funding edges, the history
coverage the wallet analysis actually reached, and HYPOTHESIS for anything
inferred (a funder shared with other creators). A single funding edge or a
shared funder never establishes common control or fraud:
`common_control` is always NOT_ESTABLISHED. ATLAS CLEAR still means only that
the three domains held at the instant: not a safe token, and not a SENTINEL
approval.

Since v4 the creator's own trading is read from the measured trades
(`creator_trading`): what the creator bought and sold, the bought share of the
supply (MEASURED, where the provider's initial-buy claim was only stated), and
how soon after detection the creator first sold. Funding and trading are
joined on evidence only: a funder of the creator (direct or two hops) that
itself traded the token is an EVIDENCED link (`FUNDER_TRADED`), a caution
(`CREATOR_FUNDER_TRADED_WATCH`), never a finding of common control. No domain
verdict rule changed.
"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from src.agents.atlas.models import AtlasDomain
from src.agents.atlas.policy import ATLAS_POLICY_V2
from src.offline import evidence as depth
from src.offline.evidence import trade_events
from src.offline.findings import AgentFinding, ref
from src.offline.pointintime import CaseView

CAPABILITY: Final = "atlas.solana-integrity-offline-v4"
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


def holder_timeline(view: CaseView) -> dict[str, Any]:
    """Every admissible decoded holder read, in order, with the steps between them."""
    reads = [item for item in view.all("HOLDER_READ") if item.status == "DECODED"]
    detected = view.launch.first_detected_at
    rows = []
    for item in reads:
        rows.append(
            {
                "after_detection_seconds": round((item.known_at - detected).total_seconds(), 3),
                "schedule_offset_seconds": item.facts.get("schedule_offset_seconds"),
                "top10_share": item.facts.get("top10_share_excl_curve"),
                "top1_share": item.facts.get("top1_share_excl_curve"),
                "creator_among_top": item.facts.get("creator_among_top"),
                "source": item.source,
            }
        )
    shares = [_decimal(row["top10_share"]) for row in rows]
    steps = [
        later - earlier
        for earlier, later in zip(shares, shares[1:], strict=False)
        if earlier is not None and later is not None
    ]
    known = sorted(
        {int(o) for o in (row["schedule_offset_seconds"] for row in rows) if isinstance(o, int)}
    )
    return {
        "reads": len(rows),
        "points": rows[-8:],
        "scheduled_offsets_known": known,
        "max_top10": None if not any(shares) else str(max(v for v in shares if v is not None)),
        "largest_step_rise": None if not steps else str(max(steps)),
        "largest_step_fall": None if not steps else str(min(steps)),
        "creator_ever_among_top": any(row["creator_among_top"] is True for row in rows),
        "coverage": "NONE" if not rows else "SINGLE_READ" if len(rows) == 1 else "SERIES",
        "scope": "largest token accounts only; smaller holders UNKNOWN",
    }


def relations(view: CaseView) -> dict[str, Any]:
    """The creator's funding relations by evidence class; nothing inferred is a fact."""
    funding = view.funding
    checkpoint = funding.checkpoint
    history = (
        "NOT_EXPORTED"
        if not funding.wallet_memory_available
        else "NOT_ANALYSED_BY_INSTANT"
        if checkpoint is None
        else str(checkpoint.coverage or "COVERAGE_UNKNOWN")
    )
    return {
        "knowledge_mode": view.mode.value,
        "creator_known": view.creator is not None,
        "history_coverage": history,
        "history_reached_start": None if checkpoint is None else checkpoint.reached_start,
        "evidenced_direct": len(funding.incoming),
        "evidenced_two_hop": len(funding.indirect),
        "hypotheses": [
            {"code": "SHARED_FUNDER", "funder_creators": count, "status": "HYPOTHESIS"}
            for _, count in funding.shared_funders
        ],
        "common_control": "NOT_ESTABLISHED",
        "note": "a funding edge shows a transfer, not control; a shared funder is a "
        "hypothesis to examine, never a finding of common control or fraud",
    }


def creator_trading(view: CaseView) -> dict[str, Any]:
    """The creator's measured trades and its funders' trades, as known by the instant."""
    events, _, _ = trade_events(view)
    if view.creator is None:
        return {"available": False, "reason": "CREATOR_NOT_KNOWN_YET"}
    if not events:
        return {"available": False, "reason": "NO_TRADES_RECORDED"}
    creator = view.creator.address
    own = [item for item in events if item.facts.get("trader") == creator]
    bought = sum(
        (_decimal(item.facts.get("base_raw")) or Decimal(0))
        for item in own
        if item.facts.get("side") == "BUY"
    )
    sold = sum(
        (_decimal(item.facts.get("base_raw")) or Decimal(0))
        for item in own
        if item.facts.get("side") == "SELL"
    )
    curve = view.latest("CURVE_READ")
    supply = None if curve is None else _decimal(curve.facts.get("token_total_supply"))
    sells = sorted(
        item.event_time or item.known_at for item in own if item.facts.get("side") == "SELL"
    )
    funders = {edge.source for edge in view.funding.incoming} | {
        funder for funder, _ in view.funding.indirect
    }
    traders = {
        item.facts.get("trader") for item in events if isinstance(item.facts.get("trader"), str)
    }
    funder_traded = sorted(funders & traders - {creator})
    detected = view.launch.first_detected_at
    return {
        "available": True,
        "basis": "MEASURED (decoded trades) and EVIDENCED funding edges",
        "creator_trades": len(own),
        "creator_bought_raw": str(bought),
        "creator_sold_raw": str(sold),
        "creator_bought_share_of_supply": None
        if not supply or not bought
        else str((bought / supply).quantize(Decimal("0.0001"))),
        "creator_sold_share_of_bought": None
        if not bought
        else str((sold / bought).quantize(Decimal("0.0001"))),
        "first_creator_sell_after_detection_seconds": None
        if not sells
        else round((sells[0] - detected).total_seconds(), 3),
        "funders_known": len(funders),
        "funders_that_traded": len(funder_traded),
        "links": [{"code": "FUNDER_TRADED", "status": "EVIDENCED"} for _ in funder_traded],
        "common_control": "NOT_ESTABLISHED",
        "scope": "recorded trades only (counts are lower bounds where coverage is partial)",
    }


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
    timeline = holder_timeline(view)
    step = _decimal(timeline.get("largest_step_rise"))
    if step is not None and step >= TOP10_RISE_WATCH:
        cautions.append("HOLDER_CONCENTRATION_STEP_RISE_WATCH")
    if timeline["creator_ever_among_top"] and "CREATOR_AMONG_TOP_HOLDERS" not in cautions:
        cautions.append("CREATOR_WAS_AMONG_TOP_HOLDERS")
    related = relations(view)
    trading = creator_trading(view)
    if trading.get("available"):
        bought_share = _decimal(trading.get("creator_bought_share_of_supply"))
        if bought_share is not None and bought_share >= INITIAL_BUY_SHARE_WATCH:
            cautions.append("CREATOR_MEASURED_BUY_SHARE_WATCH")
        if int(trading.get("funders_that_traded") or 0) > 0:
            cautions.append("CREATOR_FUNDER_TRADED_WATCH")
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
            "holder_timeline": timeline,
            "creator_links": links,
            "relations": related,
            "creator_trading": trading,
            "clear_means": "the three domains held at the instant; not a safe token, "
            "not a SENTINEL approval",
        },
    )
