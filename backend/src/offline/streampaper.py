"""The stream paper pilot's evaluation (RH-STREAM-PAPER-PILOT-01, -02): ten agents, then paper.

    uv run python -m src.offline.streampaper --result RESULT.json --out DIR

Reads the private result file `src.solana.live.stream_pilot` wrote and, under
the network lock, with no provider and no model call:

1. **Agents.** The run's evidence bundle goes through the offline decision
   process (`pipeline.run`, all ten roles: ORBIT, ATLAS, SIGNAL, VECTOR,
   PULSE, ANCHOR, FUSE, COMMANDER, SENTINEL, LEDGER) at exactly the instants
   the stream judged eligible, each on a STRICT point-in-time view (nothing
   known after the instant). PULSE watches only a VECTOR setup from an earlier
   instant. No rule is relaxed and no coverage is added: an ineligible instant
   is never shown to the roles.
2. **Paper.** A virtual book (`PAPER_TERMS` of the plan, fixed before the run
   and bound by its digest) enters only where every condition of
   `ENTRY_REQUIRES` holds, and fills at the state the stream proved
   `fill_delay_seconds` *after* the decision (never at the price the decision
   saw, never at a state not yet proven), with the indicative quote of that
   state: the curve's fees, the constant product's impact, a one-lamport
   rounding margin, the 1 % haircut and the network costs (ASSUMPTION).
   Exits follow `EXIT_RULES` on later proven states. A fill or exit without a
   quotable proven state does not happen; a position that cannot be closed
   on proven evidence is marked `UNEVIDENCED` and kept out of the evidenced
   result. No run is forced to trade.

v2 (`paper-stream-pilot-v2`, PILOT_02): "ATLAS not blocked" is no longer
enough. ATLAS without a mint or holder read is INSUFFICIENT_DATA, which v1's
`ATLAS_NOT_BLOCKED_NO_HARD_RISK` let through. An entry now needs the security
*established* at the instant (`SECURITY_VERIFIED`: ATLAS CLEAR with the
contract and holder domains PASS on fresh reads), holder concentration within
the plan's limit and real SOL liquidity on the fill state. Optional analysis
(creator history, funders, sentiment) is reported apart and never gates.
Beside the agents' book, fixed hypotheses (`HYPOTHESES`) run the same
mechanics (same instants, security, fills, exits, costs) so the agents' path
can be compared with simpler rules on the same evidence.

Everything is HYPOTHETICAL_NOT_EXECUTABLE: there is no order, intent,
signature or transaction anywhere here (`tests/offline/test_safety.py`),
`trade_release` stays NOT_GRANTED and SENTINEL's admission is recorded
unchanged beside each decision. One small run says nothing about
profitability; the output says so.
"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from src.ledger.decisions import GENESIS, canonical, entry_hash
from src.offline import pipeline, protected
from src.offline.boundary import network_locked
from src.offline.contract import parse
from src.offline.pipeline import ReplayConfig, Trigger
from src.offline.pointintime import KnowledgeMode

STUDY: Final = "stream-paper-evaluation-v2"
PAPER_RULES: Final = "paper-stream-pilot-v2"
LABEL: Final = "HYPOTHETICAL_NOT_EXECUTABLE (virtual book, no order, no fill on any chain)"
LEDGER_FORMAT: Final = "rh-paper-ledger-v1"
BPS: Final = 10_000
# Every one of these must hold at a decision for a paper entry (fixed a priori).
ENTRY_REQUIRES: Final = (
    "AGENT_INSTANT_ELIGIBLE",
    "PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP",
    "SECURITY_VERIFIED",
    "HOLDER_CONCENTRATION_WITHIN_LIMIT",
    "FUSE_NOT_ADVERSE",
    "COMMANDER_NOT_REJECTING",
    "STANDARD_CURVE",
    "LIQUIDITY_SUFFICIENT",
    "FILL_STATE_PROVEN_AND_QUOTED",
    "PAPER_LIMITS",
)
# The security conditions every hypothesis shares (none may trade without them).
SECURITY_CONDITIONS: Final = ("SECURITY_VERIFIED", "HOLDER_CONCENTRATION_WITHIN_LIMIT")
# Fixed before any run (no outcome read): what each compared rule needs on top
# of the shared conditions at an eligible, agent-evaluated instant.
HYPOTHESES: Final = {
    "AGENTS": "VECTOR analytical setup at an earlier instant, PULSE TRIGGERED now; "
    "FUSE not adverse, COMMANDER not rejecting",
    "FLOW_MOMENTUM": "ORBIT's flow bands now: net flow POSITIVE, buy pressure POSITIVE, "
    "price move UP (no agent setup needed)",
    "FIRST_SECURE_INSTANT": "the first instant of a follow at which the security holds "
    "(a naive baseline: no market signal at all)",
}
MOMENTUM_CODES: Final = (
    "FLOW_NET_FLOW_POSITIVE",
    "FLOW_BUY_PRESSURE_POSITIVE",
    "FLOW_PRICE_MOVE_UP",
)
EXIT_RULES: Final = ("TAKE_PROFIT", "STOP_LOSS", "SETUP_INVALIDATED", "MAX_HOLD", "FOLLOW_END")
TERM_KEYS: Final = frozenset(
    {
        "rules",
        "mode",
        "trade_release",
        "virtual_capital_lamports",
        "entry_lamports",
        "max_open_positions",
        "max_entries_per_curve",
        "max_entries",
        "max_realized_loss_lamports",
        "fill_delay_seconds",
        "take_profit",
        "stop_loss",
        "max_hold_seconds",
        "haircut_bps",
        "network_fee_lamports_per_side",
        "token_account_rent_lamports",
        "curve_variants",
        "security_required",
        "optional_analysis",
    }
)
ATLAS_HARD: Final = "RISK_EVIDENCED_HARD"
COMMANDER_REJECTS: Final = frozenset({"REJECT_ANALYTICAL", "RELEASE_FROM_INTENSIVE_WATCH"})


class EvaluationRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _at(value: Any) -> datetime:
    return datetime.fromisoformat(str(value))


def _plan_digest(plan: Mapping[str, Any]) -> str:
    """The plan's own digest rule (`stream_pilot._digest`), restated: no import crosses."""
    body = {key: value for key, value in plan.items() if key != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Terms:
    capital: int
    entry: int
    max_open: int
    max_per_curve: int
    max_entries: int
    max_loss: int
    fill_delay: timedelta
    take_profit: Decimal
    stop_loss: Decimal
    max_hold: timedelta
    haircut_bps: int
    network_fee: int
    rent: int
    max_top10: Decimal
    min_real_sol: int

    @staticmethod
    def of(paper: Mapping[str, Any]) -> "Terms":
        if set(paper) != TERM_KEYS or paper.get("rules") != PAPER_RULES:
            raise EvaluationRefused("PAPER_TERMS_UNKNOWN")
        if paper.get("mode") != "PAPER" or paper.get("trade_release") != "NOT_GRANTED":
            raise EvaluationRefused("PAPER_TERMS_NOT_PAPER")
        if list(paper["curve_variants"]) != ["STANDARD"]:
            raise EvaluationRefused("PAPER_TERMS_CURVE_VARIANTS")
        security = paper["security_required"]
        if security.get("atlas_verdict") != "CLEAR" or sorted(
            security.get("domains_pass") or []
        ) != ["contract_integrity", "holder_integrity"]:
            raise EvaluationRefused("PAPER_TERMS_SECURITY")
        return Terms(
            capital=int(paper["virtual_capital_lamports"]),
            entry=int(paper["entry_lamports"]),
            max_open=int(paper["max_open_positions"]),
            max_per_curve=int(paper["max_entries_per_curve"]),
            max_entries=int(paper["max_entries"]),
            max_loss=int(paper["max_realized_loss_lamports"]),
            fill_delay=timedelta(seconds=float(paper["fill_delay_seconds"])),
            take_profit=Decimal(str(paper["take_profit"])),
            stop_loss=Decimal(str(paper["stop_loss"])),
            max_hold=timedelta(seconds=int(paper["max_hold_seconds"])),
            haircut_bps=int(paper["haircut_bps"]),
            network_fee=int(paper["network_fee_lamports_per_side"]),
            rent=int(paper["token_account_rent_lamports"]),
            max_top10=Decimal(str(security["max_top10_share_excl_curve"])),
            min_real_sol=int(security["min_real_sol_lamports"]),
        )


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def buy_quote(basis: Mapping[str, Any], lamports: int, haircut_bps: int) -> tuple[int, int]:
    """(minimum, expected) raw tokens for `lamports` spent in all on one proven
    standard state: `tradestream.curve_quote`'s BUY arithmetic, restated."""
    if lamports <= 0:
        raise ValueError("AMOUNT_NOT_POSITIVE")
    vs, vt = (int(v) for v in basis["virtual"])
    fee, creator = int(basis["fee_bps"]), int(basis["creator_fee_bps"])
    curve_in = lamports * BPS // (BPS + fee + creator)
    while curve_in > 0 and (
        curve_in + _ceil_div(curve_in * fee, BPS) + _ceil_div(curve_in * creator, BPS) > lamports
    ):
        curve_in -= 1
    margin = curve_in - 1
    if margin <= 0:
        raise ValueError("AMOUNT_TOO_SMALL")
    expected = vt * margin // (vs + margin)
    if expected > int(basis["real"][1]):
        raise ValueError("EXCEEDS_REAL_TOKEN_RESERVES")
    return expected * (BPS - haircut_bps) // BPS, expected


def sell_quote(basis: Mapping[str, Any], tokens: int, haircut_bps: int) -> tuple[int, int]:
    """(minimum, expected) lamports for selling `tokens` on one proven standard
    state: `tradestream.curve_quote`'s SELL arithmetic, restated (the offline
    side imports nothing of `src.solana`; a test pins both equal)."""
    if tokens <= 0:
        raise ValueError("AMOUNT_NOT_POSITIVE")
    vs, vt = (int(v) for v in basis["virtual"])
    real_sol = int(basis["real"][0])
    gross = vs * tokens // (vt + tokens)
    if gross > real_sol:
        raise ValueError("EXCEEDS_REAL_SOL_RESERVES")
    fee, creator = int(basis["fee_bps"]), int(basis["creator_fee_bps"])
    net = max(0, gross - _ceil_div(gross * fee, BPS) - _ceil_div(gross * creator, BPS))
    return net * (BPS - haircut_bps) // BPS, net


def mid(basis: Mapping[str, Any]) -> Decimal:
    """The curve's marginal price (lamports per raw token) on a proven state."""
    vs, vt = (Decimal(int(v)) for v in basis["virtual"])
    return vs / vt


@dataclass
class PaperLog:
    """The virtual book's hash chain (apart from LEDGER's decision protocol,
    which by design records no fill or result)."""

    entries: list[dict[str, Any]] = field(default_factory=list)
    head: str = GENESIS

    def append(self, record: Mapping[str, Any]) -> None:
        sequence = len(self.entries)
        digest = entry_hash(self.head, sequence, {"label": LABEL, **record})
        self.entries.append(
            {
                "sequence": sequence,
                "previous": self.head,
                "hash": digest,
                "record": {"label": LABEL, **record},
            }
        )
        self.head = digest


@dataclass
class Position:
    follow: int
    mint: str
    decision_at: datetime
    fill_at: datetime
    lamports_in: int
    tokens: int
    tokens_expected: int
    entry_mid: Decimal
    invalidation: Decimal | None
    exit_due: str | None = None
    exit_due_at: datetime | None = None
    closed: dict[str, Any] | None = None
    # The segment and follow that opened it, when an earlier segment of the
    # event-driven operation carried it here (else None: opened in this run).
    origin: dict[str, Any] | None = None


def _schedule(
    document: Mapping[str, Any], launches: Mapping[str, datetime]
) -> tuple[dict[str, tuple[Trigger, ...]], str]:
    """The eligible decision instants per launch, as offsets after detection."""
    found: dict[str, list[timedelta]] = {}
    for item in document["instants"]:
        if not item["eligible"]:
            continue
        offset = _at(item["at"]) - launches[item["launch_id"]]
        if offset < timedelta(0):
            continue
        found.setdefault(item["launch_id"], []).append(offset)
    schedule = {
        key: tuple(Trigger(offset) for offset in sorted(set(values)))
        for key, values in sorted(found.items())
    }
    digest = hashlib.sha256(
        canonical(
            {key: [t.offset.total_seconds() for t in value] for key, value in schedule.items()}
        ).encode()
    ).hexdigest()
    return schedule, digest


def security_check(record: Mapping[str, Any], terms: Terms) -> tuple[list[str], dict[str, Any]]:
    """What the security must *establish* at the instant (v2), and the
    record of it: required domains apart from optional analysis."""
    agents = record["agents"]
    roles = (record.get("analysis") or {}).get("roles", {})
    atlas = agents["ATLAS"]
    detail = atlas.get("detail") or {}
    failed: list[str] = []
    verified = (
        atlas["verdict"] == "CLEAR"
        and detail.get("contract_integrity") == "PASS"
        and detail.get("holder_integrity") == "PASS"
        and roles.get("ATLAS", {}).get("judgement") != ATLAS_HARD
    )
    if not verified:
        failed.append("SECURITY_VERIFIED")
    top10 = detail.get("top10_share_excl_curve")
    if top10 is None or Decimal(str(top10)) > terms.max_top10:
        failed.append("HOLDER_CONCENTRATION_WITHIN_LIMIT")
    gaps = list(atlas.get("data_gaps") or [])
    optional = ("WALLET_MEMORY", "CREATOR_HISTORY", "CREATOR_COVERAGE", "CREATOR_PARTIAL")
    report = {
        "atlas": atlas["verdict"],
        "contract_integrity": detail.get("contract_integrity"),
        "holder_integrity": detail.get("holder_integrity"),
        "top10_share_excl_curve": top10,
        "required_missing": [g for g in gaps if not g.startswith(optional)],
        "optional_missing": [g for g in gaps if g.startswith(optional)],
        "cautions": list(atlas.get("reason_codes") or [])[:8],
    }
    return failed, report


def entry_check(
    record: Mapping[str, Any], terms: Terms | None = None
) -> tuple[list[str], dict[str, Any] | None]:
    """The agent conditions of `ENTRY_REQUIRES` on one decision record: what
    failed, and the VECTOR setup PULSE triggered on (when it did)."""
    failed: list[str] = []
    if record.get("stage_reached") != "SENTINEL":
        return ["AGENT_INSTANT_ELIGIBLE"], None
    agents = record["agents"]
    roles = (record.get("analysis") or {}).get("roles", {})
    if agents["PULSE"]["verdict"] != "TRIGGERED":
        failed.append("PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP")
    if terms is not None:
        failed.extend(security_check(record, terms)[0])
    elif agents["ATLAS"]["verdict"] != "CLEAR":
        failed.append("SECURITY_VERIFIED")
    if roles.get("FUSE", {}).get("direction") == "ADVERSE":
        failed.append("FUSE_NOT_ADVERSE")
    if roles.get("COMMANDER", {}).get("judgement") in COMMANDER_REJECTS:
        failed.append("COMMANDER_NOT_REJECTING")
    watched = (agents["PULSE"].get("detail") or {}).get("watch")
    return failed, watched if isinstance(watched, dict) else None


def rule_check(
    rule: str, record: Mapping[str, Any], terms: Terms
) -> tuple[list[str], dict[str, Any] | None]:
    """The conditions of one compared rule (`HYPOTHESES`) at one instant."""
    if rule == "AGENTS":
        return entry_check(record, terms)
    if record.get("stage_reached") != "SENTINEL":
        return ["AGENT_INSTANT_ELIGIBLE"], None
    failed = security_check(record, terms)[0]
    if rule == "FLOW_MOMENTUM":
        codes = set(record["agents"]["ORBIT"].get("reason_codes") or [])
        failed.extend(f"MOMENTUM:{code}" for code in MOMENTUM_CODES if code not in codes)
    elif rule != "FIRST_SECURE_INSTANT":
        raise ValueError(f"unknown rule {rule}")
    return failed, None


def paper_book(
    document: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    terms: Terms,
    mints: Mapping[str, str],
    *,
    rule: str = "AGENTS",
) -> dict[str, Any]:
    """Run the virtual book over the decision records and the proven states."""
    snapshots: dict[tuple[str, str, str], Mapping[str, Any]] = {
        (s["mint"], s["grid"], s["at"]): s for s in document["snapshots"]
    }
    follows = {f["launch"]["mint"]: f for f in document["follows"]}
    by_instant: dict[tuple[str, str], Mapping[str, Any]] = {}
    for record in records:
        if record.get("stage_reached") == "SENTINEL":
            by_instant[(mints[record["launch_id"]], record["decision_at"])] = record
    instants = sorted(
        {(s["at"], s["mint"]) for s in document["snapshots"] if s["grid"] == "DECISION"},
        key=lambda item: (_at(item[0]), follows[item[1]]["number"]),
    )
    log = PaperLog()
    positions: list[Position] = []
    decisions: list[dict[str, Any]] = []
    refusals: Counter[str] = Counter()
    realized = 0
    cash = terms.capital
    entries = 0
    plan = document["plan"]
    # A segment of the event-driven operation (its plan names a carry, maybe
    # empty): its stream end is a technical boundary. A follow released by it
    # is no FOLLOW_END and a position still open there is carried, not closed.
    segment = "carry" in plan
    for item in plan.get("carry") or []:
        mint = str(item["launch"]["mint"])
        for held in item["positions"]:
            if held["rule"] != rule:
                continue
            follow_here = follows.get(mint)
            position = Position(
                follow=0 if follow_here is None else int(follow_here["number"]),
                mint=mint,
                decision_at=_at(held["decision_at"]),
                fill_at=_at(held["fill_at"]),
                lamports_in=int(held["lamports_in"]),
                tokens=int(held["tokens_minimum"]),
                tokens_expected=int(held["tokens_expected"]),
                entry_mid=Decimal(str(held["entry_mid"])),
                invalidation=None
                if held["invalidation"] is None
                else Decimal(str(held["invalidation"])),
                origin={"run_id": held["origin_run_id"], "follow": held["origin_follow"]},
            )
            positions.append(position)
            cash -= position.lamports_in + terms.network_fee + terms.rent
            log.append(
                {
                    "event": "PAPER_POSITION_CARRIED_IN",
                    "follow": position.follow,
                    "fill_at": held["fill_at"],
                    "origin": position.origin,
                }
            )

    def fill_state(mint: str, at: datetime) -> Mapping[str, Any] | None:
        snap = snapshots.get((mint, "FILL", (at + terms.fill_delay).isoformat()))
        if snap is None or not snap["eligible"] or snap["quote_basis"] is None:
            return None
        if snap["mayhem"]:
            return None
        return snap

    def close(position: Position, snap: Mapping[str, Any], reason: str, at: datetime) -> None:
        nonlocal realized, cash
        basis = snap["quote_basis"]
        minimum, _ = sell_quote(basis, position.tokens, terms.haircut_bps)
        # Curve fees and impact only: the unhaircut tokens sold at the unhaircut price.
        _, expected = sell_quote(basis, position.tokens_expected, terms.haircut_bps)
        out = minimum - terms.network_fee
        cost = position.lamports_in + terms.network_fee + terms.rent
        exit_mid = mid(basis)
        before = (Decimal(position.lamports_in) * (exit_mid / position.entry_mid - 1)).quantize(
            Decimal(1)
        )
        net = out - cost
        position.closed = {
            "reason": reason,
            "decision_at": at.isoformat(),
            "fill_at": snap["at"],
            "hold_seconds": (_at(snap["at"]) - position.fill_at).total_seconds(),
            "exit_real_sol_lamports": int(basis["real"][0]),
            "evidenced": True,
            "exit_mid": str(exit_mid),
            "return_mid": str((exit_mid / position.entry_mid - 1).quantize(Decimal("0.0001"))),
            "pnl_before_costs_lamports": int(before),
            "pnl_after_curve_fees_lamports": expected - position.lamports_in,
            "pnl_after_all_costs_lamports": net,
            "sell_minimum_lamports": minimum,
            "sell_expected_lamports": expected,
        }
        realized += net
        cash += out
        log.append({"event": "PAPER_EXIT", "follow": position.follow, **position.closed})

    for at_text, mint in instants:
        at = _at(at_text)
        follow = follows[mint]
        decision_snap = snapshots[(mint, "DECISION", at_text)]
        released = follow["released_at"] is not None and _at(follow["released_at"]) <= at + (
            timedelta(seconds=float(document["plan"]["limits"]["grid_seconds"]))
        )
        if segment and follow.get("release_reason") == "STREAM_END":
            released = False
        # exits first: a position is watched on every proven state of its curve
        for position in positions:
            if position.mint != mint or position.closed is not None:
                continue
            if position.exit_due is None:
                basis = decision_snap["quote_basis"] if decision_snap["eligible"] else None
                if basis is not None:
                    change = mid(basis) / position.entry_mid - 1
                    if change >= terms.take_profit:
                        position.exit_due = "TAKE_PROFIT"
                    elif change <= terms.stop_loss:
                        position.exit_due = "STOP_LOSS"
                    elif position.invalidation is not None and mid(basis) <= position.invalidation:
                        position.exit_due = "SETUP_INVALIDATED"
                if position.exit_due is None and at - position.fill_at >= terms.max_hold:
                    position.exit_due = "MAX_HOLD"
                if position.exit_due is None and released:
                    position.exit_due = "FOLLOW_END"
                position.exit_due_at = at if position.exit_due else None
            if position.exit_due is not None:
                exit_state = fill_state(mint, at)
                if exit_state is not None:
                    close(position, exit_state, position.exit_due, at)
        # then the entry decision, if the agents were asked at this instant
        case = by_instant.get((mint, at_text))
        if case is None:
            continue
        failed, setup = rule_check(rule, case, terms)
        open_now = [p for p in positions if p.closed is None]
        if not failed:
            if follow["mayhem"] or follow.get("non_sol_quote"):
                failed.append("STANDARD_CURVE")
            snap = fill_state(mint, at)
            if snap is None:
                failed.append("FILL_STATE_PROVEN_AND_QUOTED")
            elif int(snap["quote_basis"]["real"][0]) < terms.min_real_sol:
                failed.append("LIQUIDITY_SUFFICIENT")
            limits = []
            if len(open_now) >= terms.max_open:
                limits.append("MAX_OPEN_POSITIONS")
            if sum(1 for p in positions if p.mint == mint) >= terms.max_per_curve:
                limits.append("MAX_ENTRIES_PER_CURVE")
            if entries >= terms.max_entries:
                limits.append("MAX_ENTRIES")
            if -realized >= terms.max_loss:
                limits.append("MAX_REALIZED_LOSS")
            if cash < terms.entry + terms.network_fee + terms.rent:
                limits.append("VIRTUAL_CAPITAL")
            if limits:
                failed.append("PAPER_LIMITS")
        decision: dict[str, Any] = {
            "rule": rule,
            "follow": follow["number"],
            "decision_at": at_text,
            "commander_paper": "HYPOTHETICAL_ENTER" if not failed else "HYPOTHETICAL_NO_ENTRY",
            "failed": failed,
            "pulse": case["agents"]["PULSE"]["verdict"],
            "vector": case["agents"]["VECTOR"]["verdict"],
            "commander_operational": case["commander"]["reason_code"],
            "sentinel": list(case["sentinel"]["reason_codes"])[:8],
            "trade_release": "NOT_GRANTED",
        }
        decisions.append(decision)
        refusals.update(failed)
        if failed:
            continue
        assert snap is not None
        quote = snap["quote"]
        basis = snap["quote_basis"]
        tokens, expected_tokens = buy_quote(basis, terms.entry, terms.haircut_bps)
        if tokens != int(quote["minimum_out"]) or terms.entry != int(quote["amount_in"]):
            raise EvaluationRefused("QUOTE_RESTATEMENT_DIFFERS")
        vs, vt = (int(v) for v in basis["virtual"])
        invalidation = None if setup is None else Decimal(str(setup["invalidation_raw"]))
        position = Position(
            follow=follow["number"],
            mint=mint,
            decision_at=at,
            fill_at=_at(snap["at"]),
            lamports_in=terms.entry,
            tokens=tokens,
            tokens_expected=expected_tokens,
            entry_mid=Decimal(vs) / Decimal(vt),
            invalidation=invalidation,
        )
        positions.append(position)
        entries += 1
        cash -= terms.entry + terms.network_fee + terms.rent
        log.append(
            {
                "event": "PAPER_ENTRY",
                "follow": position.follow,
                "decision_at": at_text,
                "fill_at": snap["at"],
                "lamports_in": terms.entry,
                "tokens_minimum": tokens,
                "entry_mid": str(position.entry_mid),
                "quote_rules": quote["rules"],
                "fee_bps_applied": quote["fee_bps_applied"],
                "haircut_bps": quote["haircut_bps"],
                "state_age_seconds": quote["state_age_seconds"],
            }
        )
    for position in positions:
        if position.closed is not None:
            continue
        follow_snaps = [
            s
            for s in document["snapshots"]
            if s["mint"] == position.mint
            and s["grid"] == "FILL"
            and s["quote_basis"] is not None
            and _at(s["at"]) > position.fill_at
        ]
        last = follow_snaps[-1] if follow_snaps else None
        if segment:
            position.closed = {
                "reason": "OPEN_AT_SEGMENT_END",
                "evidenced": False,
                "carried": True,
                "marked_at_last_quoted_state": None if last is None else last["at"],
                "label": "OPEN: carried into the next segment; no exit is invented",
            }
            log.append({"event": "PAPER_POSITION_CARRIED_OUT", "follow": position.follow})
            continue
        position.closed = {
            "reason": "UNEVIDENCED_NO_PROVEN_EXIT_STATE",
            "evidenced": False,
            "marked_at_last_quoted_state": None if last is None else last["at"],
            "label": "NOT_EVIDENCED: excluded from the evidenced result",
        }
        log.append({"event": "PAPER_EXIT_UNEVIDENCED", "follow": position.follow})
    evidenced = [p for p in positions if p.closed and p.closed.get("evidenced")]
    nets = [int(p.closed["pnl_after_all_costs_lamports"]) for p in evidenced if p.closed]
    holds = [float(p.closed["hold_seconds"]) for p in evidenced if p.closed]
    return {
        **outcome_measures(evidenced),
        "rule": rule,
        "rule_text": HYPOTHESES[rule],
        "wins_after_all_costs": sum(1 for n in nets if n > 0),
        "losses_after_all_costs": sum(1 for n in nets if n <= 0),
        "worst_trade_after_all_costs_lamports": min(nets) if nets else None,
        "best_trade_after_all_costs_lamports": max(nets) if nets else None,
        "mean_hold_seconds": None if not holds else round(sum(holds) / len(holds), 1),
        "costs_lamports": {
            "curve_fees_and_impact": sum(
                int(p.closed["pnl_before_costs_lamports"])
                - int(p.closed["pnl_after_curve_fees_lamports"])
                for p in evidenced
                if p.closed
            ),
            "haircut_network_and_rent": sum(
                int(p.closed["pnl_after_curve_fees_lamports"])
                - int(p.closed["pnl_after_all_costs_lamports"])
                for p in evidenced
                if p.closed
            ),
        },
        "terms": {
            "rules": PAPER_RULES,
            "entry_requires": list(ENTRY_REQUIRES),
            "exit_rules": list(EXIT_RULES),
        },
        "decisions": decisions,
        "entry_refusals": dict(refusals.most_common()),
        "positions": [
            {
                "follow": p.follow,
                "mint": p.mint,
                "origin": p.origin or {"run_id": document["plan"]["run_id"], "follow": p.follow},
                "tokens_expected": p.tokens_expected,
                "invalidation": None if p.invalidation is None else str(p.invalidation),
                "decision_at": p.decision_at.isoformat(),
                "fill_at": p.fill_at.isoformat(),
                "lamports_in": p.lamports_in,
                "tokens_minimum": p.tokens,
                "entry_mid": str(p.entry_mid),
                "exit": p.closed,
            }
            for p in positions
        ],
        "entries": entries,
        "exits_evidenced": len(evidenced),
        "exits_unevidenced": len(positions) - len(evidenced),
        "pnl_before_costs_lamports": sum(
            int(p.closed["pnl_before_costs_lamports"]) for p in evidenced if p.closed
        ),
        "pnl_after_curve_fees_lamports": sum(
            int(p.closed["pnl_after_curve_fees_lamports"]) for p in evidenced if p.closed
        ),
        "pnl_after_all_costs_lamports": realized,
        "virtual_capital_lamports": terms.capital,
        "virtual_cash_end_lamports": cash,
        "ledger": {"format": LEDGER_FORMAT, "entries": log.entries, "head": log.head},
        "claim": "NONE: one small paper pilot proves no profitability",
    }


def outcome_measures(evidenced: Sequence[Position]) -> dict[str, Any]:
    """PILOT_03: hit rate, the deepest fall of the realized result (after all
    costs, in exit order) from its running peak, and the hold range. None when
    nothing closed on evidence: no trade is no measurement, never a zero."""
    closed = sorted(
        (p.closed for p in evidenced if p.closed is not None), key=lambda c: str(c["fill_at"])
    )
    nets = [int(c["pnl_after_all_costs_lamports"]) for c in closed]
    holds = [float(c["hold_seconds"]) for c in closed]
    peak = running = drawdown = 0
    for net in nets:
        running += net
        peak = max(peak, running)
        drawdown = max(drawdown, peak - running)
    return {
        "hit_rate_after_all_costs": (
            None
            if not nets
            else str(
                (Decimal(sum(1 for n in nets if n > 0)) / len(nets)).quantize(Decimal("0.0001"))
            )
        ),
        "max_drawdown_after_all_costs_lamports": None if not nets else drawdown,
        "hold_seconds": None if not holds else {"min": min(holds), "max": max(holds)},
    }


def no_trade_reasons(document: Mapping[str, Any]) -> dict[str, Any]:
    """PILOT_03: where the candidates stopped before any paper entry: the
    selection's refusals (the newest per curve) and pool exits, its screens
    and holder reads, the follows; read from the run's own selection report."""
    selection = document.get("selection") or {}
    last: dict[str, str] = {}
    left: Counter[str] = Counter()
    passed = 0
    for screen in selection.get("screens") or []:
        for mint, judged in (screen.get("judged") or {}).items():
            last[mint] = str(judged.get("code"))
            if judged.get("leaves_pool"):
                left[str(judged["leaves_pool"])] += 1
        passed += int(screen.get("passed") or 0)
    return {
        "pool": selection.get("pool"),
        "by_origin": selection.get("by_origin"),
        "screens": selection.get("screens_requested"),
        "holder_reads": selection.get("holders_requested"),
        "screened_curves": len(last),
        "passed_screen": passed,
        "eligible_candidates": sum(
            1 for c in selection.get("chosen") or [] if c.get("state") == "FOLLOWED"
        ),
        "last_refusal_per_curve": dict(Counter(last.values()).most_common()),
        "left_pool": dict(left.most_common()),
        "final_states": selection.get("states"),
        "follows": len(document.get("follows") or []),
        "eligible_instants": sum(1 for i in document.get("instants") or [] if i.get("eligible")),
        "stream_end": document.get("stream_end"),
    }


ROLES: Final = (
    "ORBIT",
    "ATLAS",
    "SIGNAL",
    "VECTOR",
    "PULSE",
    "ANCHOR",
    "FUSE",
    "COMMANDER",
    "SENTINEL",
    "LEDGER",
)


def roles_summary(records: Sequence[Mapping[str, Any]], log_entries: int) -> dict[str, Any]:
    """All ten roles: the seven specialists' verdicts (usable per
    `pipeline.USABLE`), COMMANDER's operational and hypothetical PAPER
    readings, SENTINEL's admissions (unchanged), LEDGER's protocol entries,
    and every analytical judgement beside them."""
    verdicts: dict[str, Counter[str]] = {}
    analytical: dict[str, Counter[str]] = {}
    commander: Counter[str] = Counter()
    paper_reading: Counter[str] = Counter()
    sentinel: Counter[str] = Counter()
    evaluated = 0
    for record in records:
        if record.get("stage_reached") != "SENTINEL":
            continue
        evaluated += 1
        for role, finding in record["agents"].items():
            verdicts.setdefault(role, Counter())[finding["verdict"]] += 1
        commander[record["commander"]["reason_code"]] += 1
        paper_reading[record["commander"]["hypothetical_paper_reading"]["reason_code"]] += 1
        sentinel.update(record["sentinel"]["reason_codes"])
        for role, item in (record.get("analysis") or {}).get("roles", {}).items():
            analytical.setdefault(role, Counter())[f"{item['status']}:{item['judgement']}"] += 1
    usable = {
        r: sum(n for v, n in c.items() if v in pipeline.USABLE.get(r, ()))
        for r, c in sorted(verdicts.items())
    }
    return {
        "roles": list(ROLES),
        "evaluated_instants": evaluated,
        "operational_verdicts": {r: dict(c) for r, c in sorted(verdicts.items())},
        "operational_usable": usable,
        "commander_operational": dict(commander.most_common()),
        "commander_hypothetical_paper": dict(paper_reading.most_common()),
        "sentinel_reason_codes": dict(sentinel.most_common()),
        "ledger_entries": log_entries,
        "analytical": {r: dict(c) for r, c in sorted(analytical.items())},
        "present": sorted(
            {*verdicts, *analytical}
            | ({"COMMANDER", "SENTINEL"} if evaluated else set())
            | ({"LEDGER"} if log_entries else set())
        ),
    }


@dataclass(frozen=True)
class _Replay:
    terms: Terms
    bundle: Any
    mints: dict[str, str]
    config: ReplayConfig
    result: Any


def _replay(document: Mapping[str, Any]) -> _Replay:
    """The plan checks and the agents' replay over one pilot result."""
    plan = document["plan"]
    if plan.get("digest") != _plan_digest(plan) or document.get("plan_digest") != plan["digest"]:
        raise EvaluationRefused("PLAN_DIGEST_MISMATCH")
    if plan.get("mode") != "PAPER" or plan.get("trade_release") != "NOT_GRANTED":
        raise EvaluationRefused("PLAN_NOT_PAPER")
    terms = Terms.of(plan["paper"])
    bundle = parse(dict(document["bundle"]))
    launches = {launch.launch_id: launch.first_detected_at for launch in bundle.launches}
    mints = {launch.launch_id: str(launch.mint) for launch in bundle.launches}
    schedule, schedule_digest = _schedule(document, launches)
    config = ReplayConfig(
        mode=KnowledgeMode.STRICT,
        open_after=timedelta(0),
        schedule=schedule,
        schedule_digest=schedule_digest,
    )
    return _Replay(terms, bundle, mints, config, pipeline.run(bundle, config))


def books(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Every compared rule's whole virtual book (positions, decisions and
    ledger included), as `evaluate` computes them; `evaluate` keeps only the
    agents' book whole. For reading a recorded result again, nothing else."""
    replay = _replay(document)
    return {
        name: paper_book(document, replay.result.records, replay.terms, replay.mints, rule=name)
        for name in HYPOTHESES
    }


def study_and_books(
    document: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """`evaluate` and `books` on one replay of the agents (for an interim state)."""
    replay = _replay(document)
    whole = {
        name: paper_book(document, replay.result.records, replay.terms, replay.mints, rule=name)
        for name in HYPOTHESES
    }
    return _evaluate(document, replay), whole


def evaluate(document: Mapping[str, Any]) -> dict[str, Any]:
    """Agents and the virtual book on one pilot result (network locked by the caller)."""
    return _evaluate(document, _replay(document))


def _evaluate(document: Mapping[str, Any], replay: _Replay) -> dict[str, Any]:
    plan, terms, bundle, mints = document["plan"], replay.terms, replay.bundle, replay.mints
    config, result = replay.config, replay.result
    records = result.records
    book = paper_book(document, records, terms, mints)
    keep = (
        "entries",
        "exits_evidenced",
        "exits_unevidenced",
        "pnl_before_costs_lamports",
        "pnl_after_curve_fees_lamports",
        "pnl_after_all_costs_lamports",
        "wins_after_all_costs",
        "losses_after_all_costs",
        "worst_trade_after_all_costs_lamports",
        "best_trade_after_all_costs_lamports",
        "mean_hold_seconds",
        "hit_rate_after_all_costs",
        "max_drawdown_after_all_costs_lamports",
        "hold_seconds",
        "costs_lamports",
        "entry_refusals",
    )
    hypotheses = {
        name: {
            "rule": HYPOTHESES[name],
            **{
                key: value
                for key, value in (
                    book
                    if name == "AGENTS"
                    else paper_book(document, records, terms, mints, rule=name)
                ).items()
                if key in keep
            },
        }
        for name in HYPOTHESES
    }
    security: Counter[str] = Counter()
    required_missing: Counter[str] = Counter()
    optional_missing: Counter[str] = Counter()
    for record in records:
        if record.get("stage_reached") != "SENTINEL":
            continue
        failed, report = security_check(record, terms)
        security["evaluated"] += 1
        security["verified" if not failed else "not_verified"] += 1
        security.update(f"failed:{code}" for code in failed)
        required_missing.update(report["required_missing"])
        optional_missing.update(report["optional_missing"])
    vector_setups = sum(
        1
        for r in records
        if r.get("stage_reached") == "SENTINEL"
        and r["agents"]["VECTOR"]["detail"].get("setup") is not None
    )
    pulse_triggers = sum(
        1
        for r in records
        if r.get("stage_reached") == "SENTINEL" and r["agents"]["PULSE"]["verdict"] == "TRIGGERED"
    )
    return {
        "study": STUDY,
        "label": LABEL,
        "plan_digest": plan["digest"],
        "bundle_sha256": bundle.content_sha256,
        "config": config.as_json(),
        "decisions": len(records),
        "decision_log_head": result.log.head,
        "summary": pipeline.summary(records),
        "roles": roles_summary(records, len(list(result.log.lines()))),
        "vector_setups": vector_setups,
        "pulse_triggers": pulse_triggers,
        "executions_forwarded": sum(1 for r in records if r["execution"] != "NOT_FORWARDED"),
        "security": {
            "rule": "SECURITY_VERIFIED replaces ATLAS_NOT_BLOCKED_NO_HARD_RISK (v1): "
            "not blocked is not checked",
            "instants": dict(sorted(security.items())),
            "required_evidence_missing": dict(required_missing.most_common()),
            "optional_analysis_missing": dict(optional_missing.most_common()),
        },
        "candidates": no_trade_reasons(document),
        "hypotheses": hypotheses,
        "hypotheses_claim": "a comparison on one small sample: no rule is shown profitable",
        "paper": book,
        "trade_release": "NOT_GRANTED",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="src.offline.streampaper")
    parser.add_argument("--result", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    with network_locked():
        document = json.loads(args.result.read_text(encoding="utf-8"))
        try:
            evaluation = evaluate(document)
        except EvaluationRefused as refused:
            sys.stderr.write(f"REFUSED: {refused.code}\n")
            return 2
        path = protected.write(args.out, "stream-paper", evaluation)
    brief = {
        k: v for k, v in evaluation.items() if k not in ("summary", "paper", "roles", "hypotheses")
    }
    brief["hypotheses"] = {
        name: {k: v for k, v in item.items() if k != "entry_refusals"}
        for name, item in evaluation["hypotheses"].items()
    }
    brief["paper"] = {
        k: v for k, v in evaluation["paper"].items() if k not in ("decisions", "ledger")
    }
    brief["roles_usable"] = evaluation["roles"]["operational_usable"]
    brief["written"] = str(path)
    sys.stdout.write(json.dumps(brief, indent=1, sort_keys=True, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ENTRY_REQUIRES",
    "EXIT_RULES",
    "books",
    "study_and_books",
    "buy_quote",
    "entry_check",
    "evaluate",
    "paper_book",
    "sell_quote",
]
