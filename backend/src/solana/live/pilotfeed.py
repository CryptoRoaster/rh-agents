"""The stream paper pilot's causal state (RH-STREAM-PAPER-PILOT-01, -02): pure, no I/O.

`stream_pilot` (the live run) and `replay` (offline, from the run's private
result file) drive the same `PilotFeed` with the same inputs in the same
order, so both produce the same snapshots, joins and evidence bundle. Nothing
here opens a connection or calls a provider; the live run asks the feed which
reads it wants (`wanted_reads`) and which curves to release
(`due_releases`), performs them, and journals every outcome back.

What the feed knows, and when:

- **Follows.** A detected curve is followed from its subscription for at most
  `FOLLOW_SECONDS`; it is released earlier when it shows Mayhem mode (trade or
  account state), a completed curve, or no trade for `QUIET_RELEASE_SECONDS`.
  Mayhem curves stay apart: released at once, never quoted.
- **Creation join.** The creation transaction (`getTransaction`, at
  `JOIN_DELAY_SECONDS` after the subscription) gives the creator's first buy
  and the state it left. If the stream's first chained trade starts exactly
  there, nothing was missed between creation and stream (`JOINED_DIRECT`).
  Otherwise a `finalized` listing of the curve between the creation and that
  trade shows what the stream lacks: none after the coverage window's start
  (`JOINED_LISTED`), or at most `MAX_FETCH_PER_GAP` transactions read and
  chained into the first streamed trade (`JOINED_REPAIRED`); anything else
  stays `PARTIAL:<reason>`. A join counts only from the instant it was proven
  (`known_at`): earlier instants keep their partial coverage, never
  re-labelled.
- **Breaks.** A chain break may be bridged the same way (listing, then at most
  two reads that chain the break's head to the trade after it); until then
  the coverage starts at the new section.
- **Snapshots.** On a fixed grid (`GRID_SECONDS`) the feed records each
  followed curve's causal state (`DECISION`), and `FILL_DELAY_SECONDS` later
  the state a paper fill would meet (`FILL`), with the indicative quote of
  `tradestream` or its refusal. An instant is eligible only with an open
  section, nothing waiting, no gap inside the section, the newest state fresh
  by receipt and event second, a frame within 30 s and the curve still
  followed (`streamdiag.eligibility`, plus the last three).
- **Evidence.** `evidence_bundle` turns all of it into an
  `rh-solana-evidence-v1` bundle whose every observation carries the instant
  it became known; a coverage window per eligible instant starts at
  detection only when the join was proven by then.

v2 (RH-POST-LAUNCH-PAPER-PILOT-02): **post-launch selection.** A detected
curve is no longer followed at detection (PILOT_01: a sniped launch floods
the log stream with failed transactions and the launch block cannot be
joined). Detections, and launches of earlier runs (`history`), wait in a
pool. A batched `getMultipleAccounts` *screen* of mint and curve (one read,
≤ `SCREEN_MAX_CANDIDATES` launches) measures each candidate's current state;
`_select` then chooses deterministically among those that pass every rule of
`SELECTION_RULES` (age only as a floor against the launch burst, never as a
signal): a standard SOL curve, not complete, mint and freeze authority
revoked and no restrictive or unknown extension (security before anything
else), real SOL liquidity, and positive net inflow since a baseline at least
`MIN_BASELINE_SECONDS` earlier (an earlier screen, MEASURED, or the
provider's detection claim, PROVIDER_STATED). Highest inflow per minute
wins. Its holders are read next (`getTokenLargestAccounts`; the curve's own
vault recognised by its address): top-10 outside the curve above
`MAX_TOP10_SHARE` rejects it. Only then is it followed (`start_follow`),
from that moment on: no creation join; the history before the subscription
is labelled UNKNOWN and the coverage is the observed section
(`observation: SECTION`), never extended backwards.

Selection v2 (RH-LIQUID-MARKET-PAPER-PILOT-03, `post-launch-selection-v2`):
PILOT_02 spent its five screens in four minutes, because an illiquid history
candidate made every screen "ready" while the run's launches were still below
the age floor. v2 changes *when* and *whom* a screen reads, never how a
candidate is judged (`_judge`, the security checks and floors are v1's):

- **Pacing.** The first screen waits until the run's first launches have
  crossed the age floor (`FIRST_SCREEN_SECONDS`); each later one is spaced so
  the remaining screens spread evenly up to `OBSERVATION_RESERVE_SECONDS`
  (one full follow) before the run's end, never closer than
  `SCREEN_INTERVAL_SECONDS`. A screen is sent only when a candidate past the
  age floor is due (never for young launches alone).
- **Targeted re-check.** A launch a screen found liquid while still below the
  age floor is re-screened as soon as it crosses it (one early screen, while
  two or more are left), not at the next slot.
- **Priority.** A screen holds at most `SCREEN_MAX_CANDIDATES`: first curves
  measured liquid, then unscreened launches past the floor (history first,
  then by the liquidity PumpPortal stated at detection, a pre-selection hint
  only), then curves measured with some liquidity (most first), then young
  launches to fill.
- **Leaving the pool.** Past the age floor, a curve with less real SOL than
  one paper entry (`RESCREEN_MIN_LIQUIDITY_LAMPORTS`), a curve whose reserves
  did not move between two screens `INACTIVE_SECONDS` apart, and a history
  candidate below the liquidity floor on its first screen are not screened
  again. A young launch whose screen already shows a permanent refusal
  (Mayhem, non-SOL quote, an authority, a restrictive extension) leaves too:
  refusing earlier is never weaker.

`replay` drives the rules the plan recorded, so v1 results replay unchanged.
"""

import base64
import binascii
import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Final
from uuid import NAMESPACE_URL, uuid5

from src.solana import transactions as tx
from src.solana.accounts import (
    AccountLayoutError,
    decode_bonding_curve,
    decode_mint,
    is_associated_token_account_of,
    is_bonding_curve_of,
)
from src.solana.live import streamdiag
from src.solana.live import tradestream as ts
from src.solana.programs import PUMP_FUN_PROGRAM

RULES: Final = "stream-pilot-feed-v3"
BUNDLE_FORMAT: Final = streamdiag.BUNDLE_FORMAT
GRID_SECONDS: Final = streamdiag.GRID_SECONDS
FILL_DELAY_SECONDS: Final = 5.0
FOLLOW_SECONDS: Final = 600.0
QUIET_RELEASE_SECONDS: Final = 150.0
JOIN_DELAY_SECONDS: Final = 20.0
# A listing is read at `finalized`: the newer end of its interval must have
# been received this long before.
FINALIZED_MARGIN_SECONDS: Final = 40.0
# A transaction the stream lacks counts as before the coverage window only
# when its block time lies this far before the window's start (block time
# and host clock differ by up to about two seconds).
PRE_WINDOW_MARGIN_SECONDS: Final = 3.0
MAX_FETCH_PER_GAP: Final = 2
SIGNATURE_PAGE_LIMIT: Final = 100
JOURNAL_LIMIT: Final = 10_000
ENTRY_QUOTE_LAMPORTS: Final = 100_000_000

GRID_DECISION: Final = "DECISION"
GRID_FILL: Final = "FILL"
JOINED: Final = frozenset({"JOINED_DIRECT", "JOINED_LISTED", "JOINED_REPAIRED"})
CREATION: Final = "CREATION"
JOIN_LISTING: Final = "JOIN_LISTING"
JOIN_FETCH: Final = "JOIN_FETCH"
BREAK_LISTING: Final = "BREAK_LISTING"
BREAK_FETCH: Final = "BREAK_FETCH"
LISTINGS: Final = frozenset({JOIN_LISTING, BREAK_LISTING})
SCREEN: Final = "SCREEN"
HOLDERS: Final = "HOLDERS"
SELECTION_PURPOSES: Final = frozenset({SCREEN, HOLDERS})

# -- post-launch selection (v2), fixed before the run (bound by the plan) ----------
SELECTION_RULES_V1: Final = "post-launch-selection-v1"  # PILOT_02, replay only
SELECTION_RULES: Final = "post-launch-selection-v2"
SELECTION_VERSIONS: Final = frozenset({SELECTION_RULES_V1, SELECTION_RULES})
# A floor against the launch burst only (snipers, failed-transaction floods);
# age never ranks a candidate.
MIN_CANDIDATE_AGE_SECONDS: Final = 120.0
SCREEN_INTERVAL_SECONDS: Final = 60.0
MIN_BASELINE_SECONDS: Final = 30.0
MAX_BASELINE_SECONDS: Final = 900.0
SCREEN_MAX_CANDIDATES: Final = 50  # mint + curve each: 100 accounts per read
MAX_SCREEN_READS: Final = 5
MAX_HOLDER_READS: Final = 4
HISTORY_LIMIT: Final = 24
# The curves of open paper positions a segment may carry (one per book at most).
MAX_CARRY: Final = 3
# Exit feasibility for a 0.1 SOL paper position: at least ten times the entry.
MIN_LIQUIDITY_LAMPORTS: Final = 1_000_000_000
# Net demand since the baseline at least one paper position's size: a curve
# whose buyers and sellers cancel out (or round to a few lamports) is no
# market for an entry, whatever its activity.
MIN_NET_INFLOW_LAMPORTS: Final = ENTRY_QUOTE_LAMPORTS
# `RiskLimits.max_top_ten_holder_fraction` (src/core/models.py), restated and
# pinned by a test: the system's chosen limit, not one invented here.
MAX_TOP10_SHARE: Final = Decimal("0.35")
# One followed curve may spend at most this many notifications: four follows
# stay under the run's 10 000 messages whatever one launch draws.
FOLLOW_MESSAGE_SHARE: Final = 2_400
LAMPORTS_PER_SOL: Final = 1_000_000_000

# -- selection v2: pacing and priority (no floor, limit or check changes) -----------
# The first screen: the run's first launches are a minute past the age floor.
FIRST_SCREEN_SECONDS: Final = MIN_CANDIDATE_AGE_SECONDS + 60.0
# The paced screens end this long before the run does: one full follow
# (VECTOR's section, PULSE's trigger, an exit) fits after the last one.
OBSERVATION_RESERVE_SECONDS: Final = FOLLOW_SECONDS
# Young launches only fill a screen's spare places, and only from this age on.
YOUNG_SCREEN_MIN_AGE_SECONDS: Final = MIN_CANDIDATE_AGE_SECONDS - SCREEN_INTERVAL_SECONDS
# Past the age floor, less real SOL than one paper entry is not re-screened.
RESCREEN_MIN_LIQUIDITY_LAMPORTS: Final = ENTRY_QUOTE_LAMPORTS
# Reserves unchanged between two screens at least this far apart: no trade, no market.
INACTIVE_SECONDS: Final = 120.0
# A targeted early re-check never takes the last screen.
EARLY_RECHECK_MIN_SCREENS_LEFT: Final = 2
# Pool exits of v2 (no security meaning: the candidate is only not read again).
LEAVES_POOL: Final = frozenset({"ILLIQUID", "INACTIVE", "HISTORY_BELOW_LIQUIDITY"})
# Refusals that a screen of a launch still below the age floor may already
# decide in v2 (a missing account may still be lagging: those wait).
EARLY_PERMANENT: Final = frozenset(
    {
        "CURVE_NOT_DERIVED_FROM_MINT",
        "CURVE_OWNER_MISMATCH",
        "NON_SOL_QUOTE",
        "MAYHEM_CURVE",
        "CURVE_COMPLETE",
        "MINT_AUTHORITY_PRESENT",
        "FREEZE_AUTHORITY_PRESENT",
        "RESTRICTIVE_EXTENSION_PRESENT",
        "UNRECOGNISED_TOKEN_EXTENSION",
    }
)


def _at(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Launch:
    mint: str
    curve: str
    creation_signature: str
    detected_at: str
    creator: str | None = None  # PumpPortal's claim (PROVIDER_STATED)
    # PumpPortal's `vSolInBondingCurve` at detection, decimal SOL text
    # (PROVIDER_STATED): a selection baseline, never a measured state.
    v_sol_at_detection: str | None = None


@dataclass
class Candidate:
    """A launch waiting in the pool (v2): screened, maybe chosen, maybe followed."""

    launch: Launch
    # RUN (detected in this run), HISTORY (an earlier run's or the free
    # discovery's detection) or CARRY (the curve of a paper position an
    # earlier segment left open: followed at once, never judged for an entry)
    origin: str
    pooled_at: datetime
    screens: list[dict[str, Any]] = field(default_factory=list)
    state: str = "POOLED"  # POOLED, SELECTED, CHOSEN, FOLLOWED, REJECTED:<why>
    selection: dict[str, Any] | None = None
    holders: dict[str, Any] | None = None

    @property
    def detected(self) -> datetime:
        return _at(self.launch.detected_at)


@dataclass
class Follow:
    launch: Launch
    number: int
    stream: ts.CurveTradeStream
    subscribed_at: datetime
    released_at: datetime | None = None
    release_reason: str | None = None
    creation: dict[str, Any] | None = None
    creation_link: ts.Link | None = None
    join: dict[str, Any] = field(default_factory=lambda: {"status": "NOT_CHECKED"})
    breaks: dict[str, dict[str, Any]] = field(default_factory=dict)
    repairs: list[tuple[dict[str, Any], datetime, str]] = field(default_factory=list)
    mayhem: bool = False
    complete: bool = False
    last_trade_received: datetime | None = None
    requested: set[str] = field(default_factory=set)
    non_sol_quote: bool = False
    frames: int = 0  # notifications of this follow (logs and account)
    # v2: the security evidence that let it be followed (screen and holders).
    security: dict[str, Any] | None = None

    @property
    def detected(self) -> datetime:
        return _at(self.launch.detected_at)

    def active(self, at: datetime) -> bool:
        return self.subscribed_at <= at and (self.released_at is None or at <= self.released_at)


@dataclass(frozen=True)
class ReadRequest:
    key: str
    mint: str
    purpose: str
    method: str
    signature: str | None = None
    before: str | None = None
    until: str | None = None
    gap: str | None = None
    accounts: tuple[str, ...] | None = None  # SCREEN: mint, curve per candidate

    def as_json(self) -> dict[str, Any]:
        return {
            k: list(v) if isinstance(v, tuple) else v
            for k, v in vars(self).items()
            if v is not None
        }

    @staticmethod
    def of(value: Mapping[str, Any]) -> "ReadRequest":
        return ReadRequest(
            key=str(value["key"]),
            mint=str(value["mint"]),
            purpose=str(value["purpose"]),
            method=str(value["method"]),
            signature=value.get("signature"),
            before=value.get("before"),
            until=value.get("until"),
            gap=value.get("gap"),
            accounts=None if value.get("accounts") is None else tuple(value["accounts"]),
        )


def interval_listing(listing: Sequence[Any], streamed: set[str]) -> dict[str, Any]:
    """A `getSignaturesForAddress` page against the signatures the stream delivered."""
    entries = [
        {
            "signature": item.get("signature"),
            "slot": item.get("slot"),
            "failed": item.get("err") is not None,
            "block_time": item.get("blockTime"),
        }
        for item in listing
        if isinstance(item, Mapping)
    ]
    missing = [entry for entry in entries if entry["signature"] not in streamed]
    return {
        "listed": len(entries),
        "page_full": len(entries) >= SIGNATURE_PAGE_LIMIT,
        "streamed_in_listing": len(entries) - len(missing),
        "missing_successful": [e for e in missing if not e["failed"]],
        "missing_failed": sum(1 for e in missing if e["failed"]),
    }


# -- v2: screen and holder facts (pure) ------------------------------------------------


def _share(amount: int, supply: int) -> str | None:
    if supply <= 0:
        return None
    exact = Decimal(amount) / Decimal(supply)
    return format(exact.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")


def _account_bytes(value: Any) -> tuple[bytes, str] | None:
    """(data, owner) of one screened account; None when it does not exist."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("account malformed")
    data, owner = value.get("data"), value.get("owner")
    if not isinstance(data, str) or not isinstance(owner, str):
        raise ValueError("account malformed")
    return base64.b64decode(data, validate=True), owner


def screen_facts(launch: Launch, mint_value: Any, curve_value: Any) -> dict[str, Any]:
    """One candidate's mint and curve as a screen read them (MEASURED)."""
    facts: dict[str, Any] = {"mint_status": "DECODED", "curve_status": "DECODED"}
    try:
        raw = _account_bytes(mint_value)
        if raw is None:
            facts["mint_status"] = "NOT_FOUND"
        else:
            mint = decode_mint(*raw)
            facts["mint"] = {
                "token_program": mint.token_program,
                "supply_raw": str(mint.supply_raw),
                "decimals": mint.decimals,
                "mint_authority": mint.mint_authority,
                "freeze_authority": mint.freeze_authority,
                "extensions": list(mint.extensions),
                "restrictive_extensions": list(mint.restrictive_extensions),
                "unknown_extensions": list(mint.unknown_extensions),
            }
    except (AccountLayoutError, ValueError, binascii.Error):
        facts["mint_status"] = "LAYOUT_ERROR"
    try:
        raw = _account_bytes(curve_value)
        if raw is None:
            facts["curve_status"] = "NOT_FOUND"
        elif raw[1] != PUMP_FUN_PROGRAM:
            facts["curve_status"] = "OWNER_MISMATCH"
        else:
            curve = decode_bonding_curve(raw[0])
            facts["curve"] = {
                "virtual_sol": curve.virtual_quote_reserves,
                "virtual_token": curve.virtual_token_reserves,
                "real_sol": curve.real_quote_reserves,
                "real_token": curve.real_token_reserves,
                "token_total_supply": curve.token_total_supply,
                "complete": curve.complete,
                "mayhem": curve.is_mayhem_mode,
                "quote_mint": curve.quote_mint,
                "creator": curve.creator,
            }
    except (AccountLayoutError, ValueError, binascii.Error):
        facts["curve_status"] = "LAYOUT_ERROR"
    facts["curve_derived_from_mint"] = is_bonding_curve_of(launch.curve, launch.mint)
    return facts


def holder_read_facts(
    launch: Launch, screen: Mapping[str, Any], answer: Any, *, creator: str | None
) -> dict[str, Any]:
    """Concentration among the largest token accounts, the curve's own vault
    apart: recognised by its address (the curve's associated token account
    under the mint's token program), so no owner read is needed. A vault not
    among them fails closed (the shares would include the curve)."""
    values = answer.get("accounts") if isinstance(answer, Mapping) else None
    slot = answer.get("slot") if isinstance(answer, Mapping) else None
    mint = screen.get("mint") if isinstance(screen.get("mint"), Mapping) else None
    if mint is None:
        return {"status": "MINT_NOT_READ"}
    if not isinstance(values, list) or not 1 <= len(values) <= 20:
        return {"status": "MALFORMED_RESPONSE"}
    accounts: list[tuple[str, int]] = []
    for item in values:
        address = item.get("address") if isinstance(item, Mapping) else None
        amount = item.get("amount") if isinstance(item, Mapping) else None
        if not isinstance(address, str) or not isinstance(amount, str) or not amount.isdigit():
            return {"status": "MALFORMED_RESPONSE"}
        accounts.append((address, int(amount)))
    program, supply = str(mint["token_program"]), int(mint["supply_raw"])
    vault = [
        amount
        for address, amount in accounts
        if is_associated_token_account_of(address, launch.curve, launch.mint, program)
    ]
    others = sorted(
        (
            (address, amount)
            for address, amount in accounts
            if not is_associated_token_account_of(address, launch.curve, launch.mint, program)
        ),
        key=lambda item: -item[1],
    )
    creator_held = sum(
        amount
        for address, amount in others
        if is_associated_token_account_of(address, creator, launch.mint, program)
    )
    facts: dict[str, Any] = {
        "status": "DECODED" if vault else "CURVE_VAULT_NOT_AMONG_LARGEST",
        "slot": slot,
        "accounts_seen": len(accounts),
        "scope": "largest token accounts only (≤ 20); smaller holders are UNKNOWN",
        "curve_vault": "RECOGNISED_BY_ADDRESS" if vault else "NOT_AMONG_LARGEST",
        "curve_held_share": _share(sum(vault), supply),
        "top1_share_excl_curve": _share(others[0][1], supply) if others else None,
        "top10_share_excl_curve": _share(sum(amount for _, amount in others[:10]), supply),
        "creator_among_top": creator is not None and creator_held > 0,
        "creator_held_share": _share(creator_held, supply) if creator_held else None,
        "supply_basis": "screen mint read",
        "owners": "NOT_READ (curve vault and creator recognised by address)",
    }
    return facts


def _lamports(sol_text: str | None) -> int | None:
    try:
        value = Decimal(str(sol_text)) * LAMPORTS_PER_SOL if sol_text is not None else None
    except (InvalidOperation, ValueError):
        return None
    return None if value is None or not value.is_finite() or value <= 0 else int(value)


def _unchanged(screens: Sequence[Mapping[str, Any]], seconds: float) -> bool:
    """The newest screen's reserves equal every screen's back to one at least
    `seconds` before it: no trade moved the curve in between."""
    newest = screens[-1] if screens else None
    curve = newest.get("curve") if newest is not None else None
    if newest is None or not isinstance(curve, Mapping):
        return False
    keys = ("virtual_sol", "virtual_token", "real_sol", "real_token")
    for earlier in reversed(screens[:-1]):
        before = earlier.get("curve")
        if not isinstance(before, Mapping) or any(int(before[k]) != int(curve[k]) for k in keys):
            return False
        if (_at(newest["at"]) - _at(earlier["at"])).total_seconds() >= seconds:
            return True
    return False


# Refusals that cannot change while a candidate waits: it leaves the pool.
PERMANENT_REFUSALS: Final = frozenset(
    {
        # judged only past the age floor: a mint or curve still missing at
        # `confirmed` then is gone (failed creation, closed), not lagging
        "MINT_NOT_FOUND",
        "MINT_LAYOUT_ERROR",
        "CURVE_NOT_FOUND",
        "CURVE_LAYOUT_ERROR",
        "CURVE_NOT_DERIVED_FROM_MINT",
        "CURVE_OWNER_MISMATCH",
        "NON_SOL_QUOTE",
        "MAYHEM_CURVE",
        "CURVE_COMPLETE",
        "MINT_AUTHORITY_PRESENT",
        "FREEZE_AUTHORITY_PRESENT",
        "RESTRICTIVE_EXTENSION_PRESENT",
        "UNRECOGNISED_TOKEN_EXTENSION",
    }
)


def carried_launches(plan: Mapping[str, Any]) -> list[Launch]:
    """The curves a segment plan carries (`carry`), or none for a plan without one."""
    return [Launch(**dict(item["launch"])) for item in plan.get("carry") or []]


class PilotFeed:
    """Everything the pilot knows, fed in receipt order; see the module text."""

    def __init__(
        self,
        *,
        started_at: datetime,
        entry_quote_lamports: int = ENTRY_QUOTE_LAMPORTS,
        grid_seconds: float = GRID_SECONDS,
        fill_delay_seconds: float = FILL_DELAY_SECONDS,
        history: Sequence[Launch] = (),
        creation_join: bool = False,
        run_seconds: float | None = None,
        max_follows: int = 4,
        min_remaining_seconds: float = 240.0,
        selection_rules: str = SELECTION_RULES,
        carry: Sequence[Launch] = (),
    ) -> None:
        if not 0 < fill_delay_seconds < grid_seconds:
            raise ValueError("the fill instant lies between two decision instants")
        if selection_rules not in SELECTION_VERSIONS:
            raise ValueError("unknown selection rules")
        self.selection_rules = selection_rules
        self.started_at = started_at
        self.creation_join = creation_join
        self.run_end = (
            None if run_seconds is None else started_at + timedelta(seconds=float(run_seconds))
        )
        self.max_follows, self.min_remaining = max_follows, min_remaining_seconds
        self.pool: dict[str, Candidate] = {}
        # An open paper position is watched, not selected: its curve is chosen
        # before anything else (the entry rules judge entries, not exits).
        for launch in list(carry)[:MAX_CARRY]:
            self.pool.setdefault(
                launch.mint, Candidate(launch, "CARRY", started_at, state="CHOSEN")
            )
        for launch in list(history)[:HISTORY_LIMIT]:
            self.pool.setdefault(launch.mint, Candidate(launch, "HISTORY", started_at))
        self.screens: list[dict[str, Any]] = []
        self.selection_keys: set[str] = set()
        self.screens_requested = 0
        self.holders_requested = 0
        self.last_screen_requested: datetime | None = None
        self.in_flight: set[str] = set()
        self.entry_quote_lamports = entry_quote_lamports
        self.grid_seconds, self.fill_delay = grid_seconds, fill_delay_seconds
        self.follows: dict[str, Follow] = {}
        self.events: list[dict[str, Any]] = []
        self.snapshots: list[dict[str, Any]] = []
        self.seq = 0
        self.now = started_at
        self.last_frame_at: datetime | None = None
        self._grid_index = 0  # the next grid instant (`instant`)
        self.ended_at: datetime | None = None

    # -- bookkeeping --------------------------------------------------------------------

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _event(self, kind: str, at: datetime, **facts: Any) -> dict[str, Any]:
        entry = {"seq": self.next_seq(), "kind": kind, "at": at.isoformat(), **facts}
        self.events.append(entry)
        return entry

    def _time(self, at: datetime) -> datetime:
        """Inputs never run backwards: a host clock step back is held at the last instant."""
        self.now = max(self.now, at)
        return self.now

    def active(self) -> list[Follow]:
        return [f for f in self.follows.values() if f.released_at is None]

    # -- time ---------------------------------------------------------------------------

    def instant(self, index: int) -> tuple[datetime, str]:
        """The grid: decision instants every `grid_seconds` after the start, each
        followed `fill_delay` later by its fill instant."""
        step, fill = divmod(index, 2)
        at = self.started_at + timedelta(seconds=(step + 1) * self.grid_seconds)
        if fill:
            return at + timedelta(seconds=self.fill_delay), GRID_FILL
        return at, GRID_DECISION

    def advance(self, now: datetime) -> None:
        """Take every grid snapshot up to `now` (waiting trades expire as time passes)."""
        now = self._time(now)
        while True:
            at, grid = self.instant(self._grid_index)
            if at > now:
                return
            self._grid_index += 1
            for follow in sorted(self.follows.values(), key=lambda f: f.number):
                if not follow.active(at):
                    continue
                follow.stream.tick(at)
                self.snapshots.append(self.snapshot(follow, at, grid))

    def snapshot(self, follow: Follow, at: datetime, grid: str) -> dict[str, Any]:
        stream = follow.stream
        raw = streamdiag._snapshot(stream, at, self.last_frame_at)
        ok, reasons = streamdiag.eligibility(raw)
        in_section = stream.section_gaps()
        if in_section:
            reasons.append("GAP_IN_SECTION")
        if follow.released_at is not None and at >= follow.released_at:
            reasons.append("FOLLOW_ENDED")
        join = self._join_at(follow, at)
        start = self.coverage_from(follow, at)
        quote: dict[str, Any] | None = None
        refused: str | None = None
        basis: dict[str, Any] | None = None
        try:
            quote = ts.indicative_quote(
                stream, side=ts.Side.BUY, amount=self.entry_quote_lamports, now=at
            )
        except ts.QuoteRefused as error:
            refused = error.code
        if quote is not None:
            newest, tier, state = stream.trades[-1], ts.fee_tier(stream.trades), stream.last_state
            assert tier is not None and state is not None
            basis = {
                "virtual": [state.virtual_sol, state.virtual_token],
                "real": [newest.real_sol_reserves, newest.real_token_reserves],
                "fee_bps": tier.fee_bps,
                "creator_fee_bps": tier.creator_fee_bps,
                "fee_signature": tier.signature,
                "state_signature": newest.signature,
                "state_slot": newest.slot,
            }
        return {
            "at": at.isoformat(),
            "grid": grid,
            "mint": follow.launch.mint,
            "follow": follow.number,
            "coverage": raw["coverage"],
            "pending": raw["pending"],
            "section": raw["section"],
            "section_opened_by": raw["section_opened_by"],
            "section_first_event_time": raw["section_first_event_time"],
            "section_trades": raw["section_trades"],
            "sections": raw["sections"],
            "gaps": raw["gaps"],
            "gaps_in_section": in_section,
            "trades_admitted": raw["trades_admitted"],
            "newest_event_time": _iso(raw["newest_event_time"]),
            "newest_received_at": _iso(raw["newest_received_at"]),
            "newest_account_received_at": _iso(raw["newest_account_received_at"]),
            "last_frame_at": _iso(raw["last_frame_at"]),
            "mayhem": follow.mayhem,
            "complete": follow.complete,
            "eligible": ok and not reasons,
            "reasons": reasons,
            "join": join,
            "coverage_from": _iso(start),
            "quote": quote,
            "quote_refused": refused,
            "quote_basis": basis,
        }

    # -- inputs -------------------------------------------------------------------------

    def detect(self, launch: Launch, at: datetime, *, follow: bool, reason: str) -> Follow | None:
        """A PumpPortal claim; `follow` subscribes it now (the live run decided)."""
        at = self._time(at)
        self._event("detect", at, launch=vars(launch), follow=follow, reason=reason)
        if reason == "POOLED" and launch.mint not in self.pool:
            self.pool[launch.mint] = Candidate(launch, "RUN", at)
        if not follow:
            return None
        if launch.mint in self.follows:
            raise ValueError("a curve is followed once")
        stream = ts.CurveTradeStream(
            mint=launch.mint, curve=launch.curve, enabled=True, journal_limit=JOURNAL_LIMIT
        )
        made = Follow(launch=launch, number=len(self.follows) + 1, stream=stream, subscribed_at=at)
        self.follows[launch.mint] = made
        return made

    def start_follow(self, mint: str, at: datetime) -> Follow:
        """v2: the chosen candidate is subscribed now (the live run did it)."""
        at = self._time(at)
        candidate = self.pool[mint]
        if candidate.state != "CHOSEN" or mint in self.follows:
            raise ValueError("only a chosen candidate is followed, once")
        self._event("follow", at, mint=mint)
        candidate.state = "FOLLOWED"
        launch = candidate.launch
        stream = ts.CurveTradeStream(
            mint=launch.mint, curve=launch.curve, enabled=True, journal_limit=JOURNAL_LIMIT
        )
        made = Follow(
            launch=launch,
            number=len(self.follows) + 1,
            stream=stream,
            subscribed_at=at,
            join={
                "status": "POST_LAUNCH",
                "history_before_subscription": "UNKNOWN",
                "known_at": at.isoformat(),
            },
            security={
                "origin": candidate.origin,
                "screen": candidate.screens[-1],
                "holders": candidate.holders,
                "selection": candidate.selection,
            },
        )
        self.follows[mint] = made
        return made

    def unchoose(self, mint: str, at: datetime, reason: str) -> None:
        """v2: a chosen candidate the live run could not follow (journaled)."""
        at = self._time(at)
        self._event("unchoose", at, mint=mint, reason=reason)
        self.pool[mint].state = f"REJECTED:{reason}"[:60]

    def due_follows(self) -> list[Launch]:
        """The chosen candidates the live run should subscribe now (pure)."""
        return [c.launch for c in self.pool.values() if c.state == "CHOSEN"]

    def logs(self, mint: str, result: Mapping[str, Any], at: datetime, *, seq: int) -> None:
        at = self._time(at)
        follow = self.follows[mint]
        self.last_frame_at = at
        follow.frames += 1
        fresh = follow.stream.accept(result, at, seq=seq)
        for trade in fresh:
            follow.mayhem = follow.mayhem or trade.mayhem
            follow.non_sol_quote = follow.non_sol_quote or trade.quote_mint is not None
            follow.last_trade_received = at
        self._tick_all(at)
        self._evaluate(at)

    def account(
        self,
        mint: str,
        data: str,
        slot: int,
        at: datetime,
        *,
        seq: int,
        lamports: int | None = None,
    ) -> None:
        at = self._time(at)
        follow = self.follows[mint]
        self.last_frame_at = at
        follow.frames += 1
        follow.stream.observe_account(data, slot, at, seq=seq, lamports=lamports)
        last = follow.stream.journal[-1] if follow.stream.journal else {}
        if last.get("kind") == "account" and last.get("status") == "DECODED":
            follow.mayhem = follow.mayhem or bool(last.get("mayhem"))
            follow.complete = follow.complete or bool(last.get("complete"))
        self._tick_all(at)
        self._evaluate(at)

    def _tick_all(self, at: datetime) -> None:
        for follow in self.follows.values():
            if follow.released_at is None:
                follow.stream.tick(at)

    def release(self, mint: str, reason: str, at: datetime) -> None:
        at = self._time(at)
        follow = self.follows[mint]
        if follow.released_at is not None:
            return
        self._event("release", at, mint=mint, reason=reason)
        follow.released_at, follow.release_reason = at, reason
        status = str(follow.join.get("status"))
        if status not in JOINED and not status.startswith("PARTIAL") and status != "POST_LAUNCH":
            follow.join = {"status": "PARTIAL:RELEASED_BEFORE_PROOF", "known_at": at.isoformat()}

    def requested(self, request: ReadRequest, at: datetime) -> None:
        at = self._time(at)
        self._event("read_requested", at, request=request.as_json())
        if request.purpose in SELECTION_PURPOSES:
            self.selection_keys.add(request.key)
            self.in_flight.add(request.key)
            if request.purpose == SCREEN:
                self.screens_requested += 1
                self.last_screen_requested = at
            else:
                self.holders_requested += 1
            return
        self.follows[request.mint].requested.add(request.key)

    def skipped(self, request: ReadRequest, at: datetime, reason: str) -> None:
        """A read the run could not send (budget, cap, stop): the gap stays unproven."""
        at = self._time(at)
        self._event("read_skipped", at, request=request.as_json(), reason=reason)
        if request.purpose in SELECTION_PURPOSES:
            self.selection_keys.add(request.key)
            if request.purpose == SCREEN:
                self.screens_requested += 1  # a skipped screen still counts: no retry
                self.last_screen_requested = at
            else:
                self.holders_requested += 1
                self.pool[request.mint].state = f"REJECTED:HOLDERS_READ_{reason}"[:60]
            return
        follow = self.follows[request.mint]
        follow.requested.add(request.key)
        self._failed(follow, request, f"READ_{reason}"[:60], at)

    def read_done(
        self, request: ReadRequest, outcome: str, answer: Any, at: datetime
    ) -> dict[str, Any]:
        at = self._time(at)
        entry = self._event(
            "read_done", at, request=request.as_json(), outcome=outcome, answer=answer
        )
        if request.purpose in SELECTION_PURPOSES:
            self.in_flight.discard(request.key)
            if request.purpose == SCREEN:
                self._screen(request, outcome, answer, at)
            else:
                self._holders(request, outcome, answer, at)
            return entry
        follow = self.follows[request.mint]
        if follow.released_at is not None:
            return entry  # kept as evidence of the call; no instant after a release counts
        if outcome != "ANSWERED" or answer is None:
            self._failed(follow, request, f"{request.purpose}_{outcome}"[:60], at)
            return entry
        try:
            if request.purpose == CREATION:
                self._creation(follow, answer, at)
            elif request.purpose in LISTINGS:
                self._listing(follow, request, answer, at)
            else:
                self._fetched(follow, request, answer, at)
        except (tx.PayloadError, ValueError, KeyError, TypeError) as error:
            self._failed(follow, request, f"{request.purpose}_{type(error).__name__}"[:60], at)
        self._evaluate(at)
        return entry

    # -- v2: post-launch selection --------------------------------------------------------

    def _screen(self, request: ReadRequest, outcome: str, answer: Any, at: datetime) -> None:
        accounts = list(request.accounts or ())
        mints = accounts[0::2]
        entry: dict[str, Any] = {
            "key": request.key,
            "at": at.isoformat(),
            "outcome": outcome,
            "candidates": len(mints),
            "judged": {},
            "chosen": None,
        }
        self.screens.append(entry)
        values = answer.get("accounts") if isinstance(answer, Mapping) else None
        slot = answer.get("slot") if isinstance(answer, Mapping) else None
        if outcome != "ANSWERED" or not isinstance(values, list) or len(values) != len(accounts):
            entry["outcome"] = outcome if outcome != "ANSWERED" else "MALFORMED_RESPONSE"
            return
        entry["slot"] = slot
        for index, mint in enumerate(mints):
            candidate = self.pool.get(mint)
            if candidate is None or candidate.state != "POOLED":
                continue
            facts = screen_facts(candidate.launch, values[2 * index], values[2 * index + 1])
            candidate.screens.append(
                {"key": request.key, "at": at.isoformat(), "slot": slot, **facts}
            )
        self._select(at, entry)

    def _baseline(self, candidate: Candidate, at: datetime) -> dict[str, Any] | None:
        """The newest state at least `MIN_BASELINE_SECONDS` and at most
        `MAX_BASELINE_SECONDS` before `at`: an earlier screen (MEASURED), else
        the detection claim (PROVIDER_STATED)."""
        low, high = MIN_BASELINE_SECONDS, MAX_BASELINE_SECONDS
        for earlier in reversed(candidate.screens[:-1]):
            curve = earlier.get("curve")
            seconds = (at - _at(earlier["at"])).total_seconds()
            if isinstance(curve, Mapping) and low <= seconds <= high:
                return {
                    "virtual_sol": int(curve["virtual_sol"]),
                    "seconds": seconds,
                    "basis": "MEASURED",
                    "source": f"screen:{earlier['key']}",
                }
        stated = _lamports(candidate.launch.v_sol_at_detection)
        seconds = (at - candidate.detected).total_seconds()
        if stated is not None and low <= seconds <= high:
            return {
                "virtual_sol": stated,
                "seconds": seconds,
                "basis": "PROVIDER_STATED",
                "source": "pumpportal:subscribeNewToken:vSolInBondingCurve",
            }
        return None

    def _judge(
        self, candidate: Candidate, at: datetime, *, ignore_age: bool = False
    ) -> tuple[str | None, dict[str, Any]]:
        """`SELECTION_RULES` on the candidate's newest screen: the first rule
        it fails, or None and its inflow (SOL per minute since the baseline).
        `ignore_age` (v2) asks only what the screen already shows of a launch
        below the age floor; it never lets one pass."""
        screen = candidate.screens[-1]
        young = (at - candidate.detected).total_seconds() < MIN_CANDIDATE_AGE_SECONDS
        if young and not ignore_age:
            return "AGE_BELOW_FLOOR", {}
        if screen["mint_status"] != "DECODED":
            return f"MINT_{screen['mint_status']}", {}
        if screen["curve_status"] != "DECODED":
            return f"CURVE_{screen['curve_status']}", {}
        if not screen["curve_derived_from_mint"]:
            return "CURVE_NOT_DERIVED_FROM_MINT", {}
        curve, mint = screen["curve"], screen["mint"]
        if curve["quote_mint"] is not None and curve["quote_mint"] not in ts.SOL_QUOTE_MINTS:
            return "NON_SOL_QUOTE", {}
        if curve["mayhem"]:
            return "MAYHEM_CURVE", {}
        if curve["complete"]:
            return "CURVE_COMPLETE", {}
        if mint["mint_authority"] is not None:
            return "MINT_AUTHORITY_PRESENT", {}
        if mint["freeze_authority"] is not None:
            return "FREEZE_AUTHORITY_PRESENT", {}
        if mint["restrictive_extensions"]:
            return "RESTRICTIVE_EXTENSION_PRESENT", {}
        if mint["unknown_extensions"]:
            return "UNRECOGNISED_TOKEN_EXTENSION", {}
        detail: dict[str, Any] = {"real_sol": int(curve["real_sol"])}
        if int(curve["real_sol"]) < MIN_LIQUIDITY_LAMPORTS:
            return "LIQUIDITY_BELOW_MIN", detail
        baseline = self._baseline(candidate, at)
        if baseline is None:
            return "NO_BASELINE", detail
        inflow = int(curve["virtual_sol"]) - int(baseline["virtual_sol"])
        rate = (
            Decimal(inflow) * 60 / Decimal(str(baseline["seconds"])) / LAMPORTS_PER_SOL
        ).quantize(Decimal("0.000001"))
        detail.update(baseline=baseline, inflow_lamports=inflow, inflow_sol_per_minute=str(rate))
        if inflow <= 0:
            return "NO_NET_INFLOW", detail
        if inflow < MIN_NET_INFLOW_LAMPORTS:
            return "NET_INFLOW_BELOW_MIN", detail
        return None, detail

    def _select(self, at: datetime, entry: dict[str, Any]) -> None:
        if self.active() or len(self.follows) >= self.max_follows:
            return
        if self.holders_requested >= MAX_HOLDER_READS:
            entry["refusals"] = {"HOLDER_READS_EXHAUSTED": 1}
            return
        passing: list[tuple[Decimal, int, str]] = []
        refusals: Counter[str] = Counter()
        left: Counter[str] = Counter()
        for candidate in self.pool.values():
            if candidate.state != "POOLED" or not candidate.screens:
                continue
            if candidate.screens[-1]["key"] != entry["key"]:
                continue
            code, detail = self._judge(candidate, at)
            mint = candidate.launch.mint
            entry["judged"][mint] = {"code": code or "PASSED", **detail}
            if code is not None:
                refusals[code] += 1
                if code in PERMANENT_REFUSALS:
                    candidate.state = f"REJECTED:{code}"
                elif (leaves := self._leaves_pool(candidate, code, at)) is not None:
                    candidate.state = f"REJECTED:{leaves}"
                    entry["judged"][mint]["leaves_pool"] = leaves
                    left[leaves] += 1
                continue
            passing.append(
                (Decimal(str(detail["inflow_sol_per_minute"])), int(detail["real_sol"]), mint)
            )
        entry["refusals"] = dict(sorted(refusals.items()))
        if self.selection_rules != SELECTION_RULES_V1:
            entry["left_pool"] = dict(sorted(left.items()))
        entry["passed"] = len(passing)
        if not passing:
            return
        _, _, mint = max(passing)
        chosen = self.pool[mint]
        chosen.state = "SELECTED"
        chosen.selection = {
            "rules": self.selection_rules,
            "screen": entry["key"],
            "at": at.isoformat(),
            "rank": 1,
            "competitors": len(passing) - 1,
            **entry["judged"][mint],
        }
        entry["chosen"] = mint

    def _holders(self, request: ReadRequest, outcome: str, answer: Any, at: datetime) -> None:
        candidate = self.pool[request.mint]
        if candidate.state != "SELECTED":
            return
        if outcome != "ANSWERED" or answer is None:
            candidate.state = f"REJECTED:HOLDERS_{outcome}"[:60]
            return
        screen = candidate.screens[-1]
        curve: Mapping[str, Any] = (
            screen["curve"] if isinstance(screen.get("curve"), Mapping) else {}
        )
        creator = curve.get("creator") or candidate.launch.creator
        facts = holder_read_facts(candidate.launch, screen, answer, creator=creator)
        facts["known_at"] = at.isoformat()
        candidate.holders = facts
        if facts["status"] != "DECODED":
            candidate.state = f"REJECTED:HOLDERS_{facts['status']}"[:60]
            return
        share = facts.get("top10_share_excl_curve")
        if share is None or Decimal(str(share)) > MAX_TOP10_SHARE:
            candidate.state = "REJECTED:HOLDER_CONCENTRATION_ABOVE_LIMIT"
            return
        candidate.state = "CHOSEN"

    def _ready(self, candidate: Candidate, now: datetime) -> bool:
        """Could a screen now let this candidate pass (age and a baseline)?"""
        if candidate.state != "POOLED":
            return False
        if (now - candidate.detected).total_seconds() < MIN_CANDIDATE_AGE_SECONDS:
            return False
        if candidate.screens:
            last = (now - _at(candidate.screens[-1]["at"])).total_seconds()
            return MIN_BASELINE_SECONDS <= last <= MAX_BASELINE_SECONDS
        if candidate.origin == "HISTORY":
            return True  # its first screen is its baseline
        return _lamports(candidate.launch.v_sol_at_detection) is not None

    # -- v2: pacing, priority, leaving the pool -------------------------------------------

    def _leaves_pool(self, candidate: Candidate, code: str, at: datetime) -> str | None:
        """v2: whether a refused, still pooled candidate is worth another screen.
        Only ever stricter than v1: a candidate that leaves is never chosen."""
        if self.selection_rules == SELECTION_RULES_V1:
            return None
        if code == "AGE_BELOW_FLOOR":
            early, _ = self._judge(candidate, at, ignore_age=True)
            return early if early in EARLY_PERMANENT else None
        curve = candidate.screens[-1].get("curve")
        if not isinstance(curve, Mapping):
            return None
        real = int(curve["real_sol"])
        if candidate.origin == "HISTORY" and real < MIN_LIQUIDITY_LAMPORTS:
            return "HISTORY_BELOW_LIQUIDITY"
        if real < RESCREEN_MIN_LIQUIDITY_LAMPORTS:
            return "ILLIQUID"
        if _unchanged(candidate.screens, INACTIVE_SECONDS):
            return "INACTIVE"
        return None

    def _tier(self, candidate: Candidate, now: datetime) -> tuple[Any, ...] | None:
        """v2: a pooled candidate's place in the next screen (lower first), or
        None when a screen now could tell nothing new about it."""
        if candidate.state != "POOLED":
            return None
        age = (now - candidate.detected).total_seconds()
        mint = candidate.launch.mint
        if not candidate.screens:
            stated = _lamports(candidate.launch.v_sol_at_detection) or 0
            newest = -candidate.detected.timestamp()
            if age >= MIN_CANDIDATE_AGE_SECONDS:
                history = 0 if candidate.origin == "HISTORY" else 1
                return (1, history, -stated, newest, mint)
            if age >= YOUNG_SCREEN_MIN_AGE_SECONDS:
                return (3, 0, -stated, newest, mint)
            return None
        last = candidate.screens[-1]
        if (now - _at(last["at"])).total_seconds() < MIN_BASELINE_SECONDS:
            return None  # no baseline yet: the next screen would judge nothing new
        curve = last.get("curve")
        real = int(curve["real_sol"]) if isinstance(curve, Mapping) else 0
        tier = 0 if real >= MIN_LIQUIDITY_LAMPORTS else 2
        return (tier, 0, -real, 0, mint)

    def _early_recheck(self, candidate: Candidate, now: datetime) -> bool:
        """v2: measured liquid below the age floor, past it now: re-check it."""
        if self._tier(candidate, now) is None or not candidate.screens:
            return False
        last = candidate.screens[-1]
        curve = last.get("curve")
        floor = timedelta(seconds=MIN_CANDIDATE_AGE_SECONDS)
        return (
            isinstance(curve, Mapping)
            and int(curve["real_sol"]) >= MIN_LIQUIDITY_LAMPORTS
            and _at(last["at"]) - candidate.detected < floor <= now - candidate.detected
        )

    def next_screen_at(self) -> datetime:
        """v2: the paced instant of the next screen (`FIRST_SCREEN_SECONDS`,
        then the screens left spread evenly up to `OBSERVATION_RESERVE_SECONDS`
        before the end, never closer than `SCREEN_INTERVAL_SECONDS`)."""
        if self.last_screen_requested is None:
            return self.started_at + timedelta(seconds=FIRST_SCREEN_SECONDS)
        last = self.last_screen_requested
        spacing = SCREEN_INTERVAL_SECONDS
        left = MAX_SCREEN_READS - self.screens_requested
        if self.run_end is not None and left > 0:
            window_end = self.run_end - timedelta(seconds=OBSERVATION_RESERVE_SECONDS)
            spacing = max(spacing, (window_end - last).total_seconds() / left)
        return last + timedelta(seconds=spacing)

    def _screen_request_v2(self, now: datetime) -> ReadRequest | None:
        last = self.last_screen_requested
        if last is not None and (now - last).total_seconds() < SCREEN_INTERVAL_SECONDS:
            return None
        ranked = sorted(
            (tier, c) for c in self.pool.values() if (tier := self._tier(c, now)) is not None
        )
        if not any(tier[0] < 3 for tier, _ in ranked):
            return None  # young launches alone never spend a screen
        if now < self.next_screen_at():
            left = MAX_SCREEN_READS - self.screens_requested
            if left < EARLY_RECHECK_MIN_SCREENS_LEFT or not any(
                self._early_recheck(c, now) for _, c in ranked
            ):
                return None
        chosen = [c for _, c in ranked[:SCREEN_MAX_CANDIDATES]]
        accounts = tuple(key for c in chosen for key in (c.launch.mint, c.launch.curve))
        return ReadRequest(
            key=f"screen:{self.screens_requested + 1}",
            mint="",
            purpose=SCREEN,
            method="getMultipleAccounts",
            accounts=accounts,
        )

    def _screen_request(self, now: datetime) -> ReadRequest | None:
        if self.screens_requested >= MAX_SCREEN_READS or self.in_flight:
            return None
        if self.active() or len(self.follows) >= self.max_follows:
            return None
        if any(c.state in ("SELECTED", "CHOSEN") for c in self.pool.values()):
            return None
        if self.run_end is not None and (self.run_end - now).total_seconds() < self.min_remaining:
            return None
        if self.selection_rules != SELECTION_RULES_V1:
            return self._screen_request_v2(now)
        last = self.last_screen_requested
        if last is not None and (now - last).total_seconds() < SCREEN_INTERVAL_SECONDS:
            return None
        if not any(self._ready(c, now) for c in self.pool.values()):
            return None
        floor = MIN_CANDIDATE_AGE_SECONDS - SCREEN_INTERVAL_SECONDS
        waiting = [
            c
            for c in self.pool.values()
            if c.state == "POOLED" and (now - c.detected).total_seconds() >= floor
        ]
        waiting.sort(key=lambda c: (c.detected, c.launch.mint), reverse=True)
        chosen = waiting[:SCREEN_MAX_CANDIDATES]
        accounts = tuple(key for c in chosen for key in (c.launch.mint, c.launch.curve))
        return ReadRequest(
            key=f"screen:{self.screens_requested + 1}",
            mint="",
            purpose=SCREEN,
            method="getMultipleAccounts",
            accounts=accounts,
        )

    def selection_report(self) -> dict[str, Any]:
        return {
            "rules": self.selection_rules,
            "pool": len(self.pool),
            "by_origin": dict(sorted(Counter(c.origin for c in self.pool.values()).items())),
            "states": dict(sorted(Counter(c.state for c in self.pool.values()).items())),
            "screens_requested": self.screens_requested,
            "holders_requested": self.holders_requested,
            "screens": self.screens,
            "chosen": [
                {
                    "mint": c.launch.mint,
                    "origin": c.origin,
                    "detected_at": c.launch.detected_at,
                    "state": c.state,
                    "selection": c.selection,
                    "holders": c.holders,
                }
                for c in self.pool.values()
                if c.selection is not None
            ],
        }

    # -- joins and bridges --------------------------------------------------------------

    def _failed(self, follow: Follow, request: ReadRequest, reason: str, at: datetime) -> None:
        if request.purpose in (CREATION, JOIN_LISTING, JOIN_FETCH):
            if follow.join.get("status") not in JOINED:
                follow.join = {"status": f"PARTIAL:{reason}", "known_at": at.isoformat()}
        elif request.gap is not None and request.gap in follow.breaks:
            follow.breaks[request.gap]["status"] = f"UNBRIDGED:{reason}"

    def _creation(self, follow: Follow, answer: Mapping[str, Any], at: datetime) -> None:
        envelope = tx.from_get_transaction(answer, received_at=at, is_fixture=False)
        trades, gaps, _ = ts.trades_in(envelope, mint=follow.launch.mint)
        follow.creation = {
            "known_at": at.isoformat(),
            "failed": envelope.failed,
            "slot": envelope.slot,
            "block_time": _iso(envelope.block_time),
            "trades": [ts.trade_record(t) for t in trades],
            "gaps": [g.value for g in gaps],
        }
        for trade in trades:
            follow.repairs.append((ts.trade_record(trade), at, CREATION))
            follow.mayhem = follow.mayhem or trade.mayhem
        if envelope.failed:
            follow.join = {"status": "PARTIAL:CREATION_FAILED", "known_at": at.isoformat()}
            return
        follow.creation_link = trades[-1].link_post if trades and not gaps else None
        follow.join = {"status": "CREATION_READ", "known_at": at.isoformat()}

    def _first(self, follow: Follow) -> ts.StreamTrade | None:
        return follow.stream.trades[0] if follow.stream.trades else None

    def _evaluate(self, at: datetime) -> None:
        for follow in self.follows.values():
            if follow.join.get("status") == "CREATION_READ":
                first = self._first(follow)
                if first is None or follow.stream.pending:
                    continue
                if follow.creation_link is not None and first.link_pre == follow.creation_link:
                    follow.join = {
                        "status": "JOINED_DIRECT",
                        "known_at": at.isoformat(),
                        "first_signature": first.signature,
                    }
                else:
                    follow.join = {
                        "status": "NEEDS_LISTING",
                        "known_at": at.isoformat(),
                        "first_signature": first.signature,
                        "first_received_at": first.received_at.isoformat(),
                    }
            for item in follow.stream.breaks:
                key = str(item["before_signature"])
                if key in follow.breaks or item.get("after_signature") is None:
                    continue
                received = next(
                    (t.received_at for t in follow.stream.received if t.signature == key), None
                )
                follow.breaks[key] = {
                    "status": "OPEN",
                    "after_signature": item["after_signature"],
                    "before_signature": key,
                    "after_link": item["after_link"],
                    "before_link": item["before_link"],
                    "received_at": _iso(received),
                }
            for key, item in follow.breaks.items():
                if item["status"] == "OPEN" and any(
                    b["before_signature"] == key and b.get("filled_late_by")
                    for b in follow.stream.breaks
                ):
                    item["status"] = "UNBRIDGED:LATE_DELIVERY"

    def _streamed(self, follow: Follow) -> set[str]:
        return {
            str(entry["signature"])
            for entry in follow.stream.journal
            if entry.get("kind") == "logs" and isinstance(entry.get("signature"), str)
        }

    def _listing(self, follow: Follow, request: ReadRequest, answer: Any, at: datetime) -> None:
        if not isinstance(answer, list):
            raise ValueError("listing")
        found = interval_listing(answer, self._streamed(follow))
        if request.purpose == JOIN_LISTING:
            window_start = follow.detected - timedelta(seconds=1)
            limit = window_start - timedelta(seconds=PRE_WINDOW_MARGIN_SECONDS)
            inside = [
                e
                for e in found["missing_successful"]
                if not isinstance(e["block_time"], int) or e["block_time"] > int(limit.timestamp())
            ]
            detail = {
                **{k: v for k, v in found.items() if k != "missing_successful"},
                "missing_successful": len(found["missing_successful"]),
                "missing_in_window": [e["signature"] for e in inside],
                "known_at": at.isoformat(),
            }
            if found["page_full"]:
                follow.join = {"status": "PARTIAL:LISTING_PAGE_FULL", **detail}
            elif not inside:
                follow.join = {**follow.join, **detail, "status": "JOINED_LISTED"}
            elif len(inside) > MAX_FETCH_PER_GAP:
                follow.join = {"status": "PARTIAL:MISSING_IN_WINDOW_EXCEEDS_LIMIT", **detail}
            else:
                # Oldest first (the listing runs newest first).
                fetch = [str(e["signature"]) for e in reversed(inside)]
                follow.join = {
                    **follow.join,
                    **detail,
                    "status": "NEEDS_FETCH",
                    "fetch": fetch,
                    "fetched": {},
                }
            return
        item = follow.breaks.get(str(request.gap))
        if item is None:
            return
        missing = found["missing_successful"]
        item["listing"] = {k: v for k, v in found.items() if k != "missing_successful"}
        item["missing"] = [e["signature"] for e in missing]
        if found["page_full"] or not missing or len(missing) > MAX_FETCH_PER_GAP:
            item["status"] = (
                "UNBRIDGED:LISTING_PAGE_FULL"
                if found["page_full"]
                else "UNBRIDGED:NO_MISSING_TRANSACTION_LISTED"
                if not missing
                else "UNBRIDGED:MISSING_EXCEEDS_LIMIT"
            )
            return
        item["status"] = "NEEDS_FETCH"
        item["fetch"] = [str(e["signature"]) for e in reversed(missing)]
        item["fetched"] = {}

    def _fetched(self, follow: Follow, request: ReadRequest, answer: Any, at: datetime) -> None:
        envelope = tx.from_get_transaction(answer, received_at=at, is_fixture=False)
        trades, gaps, _ = ts.trades_in(envelope, mint=follow.launch.mint)
        for trade in trades:
            follow.repairs.append((ts.trade_record(trade), at, request.purpose))
            follow.mayhem = follow.mayhem or trade.mayhem
        record = {
            "failed": envelope.failed,
            "gaps": [g.value for g in gaps],
            "trades": [
                {"pre": t.link_pre.as_list(), "post": t.link_post.as_list(), "slot": t.slot}
                for t in trades
            ],
        }
        target = follow.join if request.purpose == JOIN_FETCH else follow.breaks[str(request.gap)]
        target.setdefault("fetched", {})[str(request.signature)] = record
        if len(target["fetched"]) < len(target.get("fetch", [])):
            return
        chain = [
            trade
            for signature in target["fetch"]
            for trade in target["fetched"][signature]["trades"]
        ]
        clean = all(
            not f["failed"] and not f["gaps"] and f["trades"] for f in target["fetched"].values()
        )
        linked = all(a["post"] == b["pre"] for a, b in zip(chain, chain[1:], strict=False))
        if request.purpose == JOIN_FETCH:
            first = self._first(follow)
            ends = (
                first is not None
                and bool(chain)
                and chain[-1]["post"] == (first.link_pre.as_list())
            )
            if clean and linked and ends:
                follow.join = {**target, "status": "JOINED_REPAIRED", "known_at": at.isoformat()}
            else:
                follow.join = {
                    **target,
                    "status": "PARTIAL:REPAIR_NOT_CHAINED",
                    "known_at": at.isoformat(),
                }
            return
        starts = bool(chain) and chain[0]["pre"] == target["after_link"]
        ends = bool(chain) and chain[-1]["post"] == target["before_link"]
        if clean and linked and starts and ends:
            target["status"], target["known_at"] = "BRIDGED", at.isoformat()
        else:
            target["status"] = "UNBRIDGED:REPAIR_NOT_CHAINED"

    def _join_at(self, follow: Follow, at: datetime) -> str:
        status = str(follow.join.get("status"))
        known = follow.join.get("known_at")
        if status in JOINED and known is not None and _at(known) <= at:
            return status
        if status in JOINED:
            return "NOT_YET_PROVEN"
        return status

    def coverage_from(self, follow: Follow, at: datetime) -> datetime | None:
        """Where the proven, contiguous trade coverage starts at `at` (None: no section)."""
        stream = follow.stream
        if not stream.sections:
            return None
        index = len(stream.sections) - 1
        bridges = {
            int(section["index"]): item
            for item in follow.breaks.values()
            if item["status"] == "BRIDGED" and _at(item["known_at"]) <= at
            for section in stream.sections
            if section.get("first_signature") == item["before_signature"]
        }
        while index > 0 and index in bridges:
            index -= 1
        first = self._first(follow)
        start_section = next(
            (
                section
                for section in stream.sections
                if first is not None and section["first_signature"] == first.signature
            ),
            None,
        )
        if (
            start_section is not None
            and index == int(start_section["index"])
            and self._join_at(follow, at) in JOINED
        ):
            return follow.detected - timedelta(seconds=1)
        opened = stream.sections[index].get("first_event_time")
        if opened is None:
            return None
        return _at(opened) + timedelta(seconds=1)

    # -- live policy (deterministic; its outcomes are journaled as inputs) ----------------

    def due_releases(self, now: datetime) -> list[tuple[str, str]]:
        due: list[tuple[str, str]] = []
        for follow in sorted(self.active(), key=lambda f: f.number):
            last = max(follow.subscribed_at, follow.last_trade_received or follow.subscribed_at)
            if follow.mayhem:
                due.append((follow.launch.mint, "MAYHEM_CURVE"))
            elif follow.non_sol_quote:
                due.append((follow.launch.mint, "NON_SOL_QUOTE_CURVE"))
            elif follow.frames >= FOLLOW_MESSAGE_SHARE:
                due.append((follow.launch.mint, "MESSAGE_SHARE"))
            elif follow.complete:
                due.append((follow.launch.mint, "CURVE_COMPLETE"))
            elif (now - follow.subscribed_at).total_seconds() >= FOLLOW_SECONDS:
                due.append((follow.launch.mint, "FOLLOW_TIME_REACHED"))
            elif (now - last).total_seconds() >= QUIET_RELEASE_SECONDS:
                due.append((follow.launch.mint, "QUIET_NO_TRADE"))
        return due

    def wanted_reads(self, now: datetime) -> list[ReadRequest]:
        """The reads the evidence needs now, most useful first, none twice."""
        wanted: list[ReadRequest] = []
        screen = self._screen_request(now)
        if screen is not None:
            wanted.append(screen)
        for candidate in self.pool.values():
            key = f"{candidate.launch.mint}:holders"
            if candidate.state == "SELECTED" and key not in self.selection_keys:
                if self.holders_requested >= MAX_HOLDER_READS:
                    continue
                wanted.append(
                    ReadRequest(
                        key=key,
                        mint=candidate.launch.mint,
                        purpose=HOLDERS,
                        method="getTokenLargestAccounts",
                    )
                )
        margin = timedelta(seconds=FINALIZED_MARGIN_SECONDS)
        for follow in sorted(self.active(), key=lambda f: f.number):
            mint = follow.launch.mint

            def add(request: ReadRequest, f: Follow = follow) -> None:
                if request.key not in f.requested:
                    wanted.append(request)

            if self.creation_join and now >= follow.subscribed_at + timedelta(
                seconds=JOIN_DELAY_SECONDS
            ):
                add(
                    ReadRequest(
                        key=f"{mint}:creation",
                        mint=mint,
                        purpose=CREATION,
                        method="getTransaction",
                        signature=follow.launch.creation_signature,
                    )
                )
            join = follow.join
            if join.get("status") == "NEEDS_LISTING" and now >= (
                _at(join["first_received_at"]) + margin
            ):
                add(
                    ReadRequest(
                        key=f"{mint}:join-listing",
                        mint=mint,
                        purpose=JOIN_LISTING,
                        method="getSignaturesForAddress",
                        before=str(join["first_signature"]),
                        until=follow.launch.creation_signature,
                    )
                )
            if join.get("status") == "NEEDS_FETCH":
                for signature in join["fetch"]:
                    add(
                        ReadRequest(
                            key=f"{mint}:join-fetch:{signature}",
                            mint=mint,
                            purpose=JOIN_FETCH,
                            method="getTransaction",
                            signature=signature,
                        )
                    )
            for key, item in follow.breaks.items():
                if (
                    item["status"] == "OPEN"
                    and item["received_at"] is not None
                    and now >= (_at(item["received_at"]) + margin)
                ):
                    add(
                        ReadRequest(
                            key=f"{mint}:break-listing:{key}",
                            mint=mint,
                            purpose=BREAK_LISTING,
                            method="getSignaturesForAddress",
                            before=key,
                            until=str(item["after_signature"]),
                            gap=key,
                        )
                    )
                if item["status"] == "NEEDS_FETCH":
                    for signature in item["fetch"]:
                        add(
                            ReadRequest(
                                key=f"{mint}:break-fetch:{key}:{signature}",
                                mint=mint,
                                purpose=BREAK_FETCH,
                                method="getTransaction",
                                signature=signature,
                                gap=key,
                            )
                        )
        return wanted

    # -- the end ------------------------------------------------------------------------

    def finish(self, at: datetime, reason: str) -> None:
        """The stream ended: snapshots up to `at`, then waiting trades expire."""
        self.advance(at)
        at = self._time(at)
        self._event("end", at, reason=reason)
        self.ended_at = at
        for follow in self.follows.values():
            follow.stream.finish()

    def follow_report(self, follow: Follow) -> dict[str, Any]:
        return {
            "number": follow.number,
            "launch": vars(follow.launch),
            "subscribed_at": follow.subscribed_at.isoformat(),
            "released_at": _iso(follow.released_at),
            "release_reason": follow.release_reason,
            "mayhem": follow.mayhem,
            "complete": follow.complete,
            "join": follow.join,
            "creation": follow.creation,
            "breaks": follow.breaks,
            "repairs": [
                {"trade": trade, "known_at": known.isoformat(), "purpose": purpose}
                for trade, known, purpose in follow.repairs
            ],
            "stream": follow.stream.report(),
            "frames": follow.frames,
            "non_sol_quote": follow.non_sol_quote,
            "security": follow.security,
            "journal": follow.stream.journal,
        }

    def digest(self) -> str:
        """What two drives of the same inputs must agree on."""
        return _digest(
            {
                "selection": self.selection_report(),
                "snapshots": self.snapshots,
                "follows": [
                    {k: v for k, v in self.follow_report(f).items() if k != "journal"}
                    for f in sorted(self.follows.values(), key=lambda f: f.number)
                ],
            }
        )


# -- the evidence bundle ------------------------------------------------------------------


def _observation(
    kind: str,
    known_at: datetime,
    *,
    status: str | None,
    basis: str,
    source: str,
    event_time: datetime | None = None,
    **facts: Any,
) -> dict[str, Any]:
    return streamdiag._observation(
        kind, known_at, status=status, basis=basis, source=source, event_time=event_time, **facts
    )


def _trade_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "signature": record["signature"],
        "event_index": record["index"],
        "slot": record["slot"],
        "side": record["side"],
        "trader": record["trader"],
        "base_raw": str(record["tokens"]),
        "quote_raw": str(record["sol"]),
        "virtual_quote_reserves": str(record["post"][0]),
        "virtual_token_reserves": str(record["post"][1]),
        "real_quote_reserves": str(record["real_post"][0]),
        "real_token_reserves": str(record["real_post"][1]),
        "payload_sha256": record["digest"],
        "mayhem_mode": record["mayhem"],
    }


def launch_id(mint: str, run_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"stream-paper-pilot:{run_id}:{mint}"))


def evidence_bundle(
    feed: PilotFeed,
    *,
    run_id: str,
    label: str,
    started_at: str,
    ended_at: str | None,
    stop_reason: str | None,
    margin_seconds: float = ts.REORDER_HOLD_SECONDS,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """An `rh-solana-evidence-v1` bundle of the followed launches (REAL public
    data) and the decision instants the agents may be evaluated at."""
    launches: list[dict[str, Any]] = []
    instants: list[dict[str, Any]] = []
    for follow in sorted(feed.follows.values(), key=lambda f: f.number):
        launch, stream = follow.launch, follow.stream
        detected = follow.detected
        ident = launch_id(launch.mint, run_id)
        items: list[dict[str, Any]] = []
        if launch.creator:
            items.append(
                _observation(
                    "NEW_TOKEN_CLAIM",
                    detected,
                    status="processed",
                    basis="PROVIDER_STATED",
                    source="pumpportal:subscribeNewToken",
                    creator=launch.creator,
                )
            )
        security = follow.security or {}
        screen = security.get("screen") if isinstance(security.get("screen"), Mapping) else None
        if screen is not None and isinstance(screen.get("mint"), Mapping):
            items.append(
                _observation(
                    "MINT_READ",
                    max(_at(screen["at"]), detected),
                    status="DECODED",
                    basis="MEASURED",
                    source="helius:getMultipleAccounts:screen",
                    **dict(screen["mint"]),
                    slot=screen.get("slot"),
                )
            )
        holders = security.get("holders") if isinstance(security.get("holders"), Mapping) else None
        if holders is not None:
            items.append(
                _observation(
                    "HOLDER_READ",
                    max(_at(holders["known_at"]), detected),
                    status=str(holders["status"]),
                    basis="MEASURED",
                    source="helius:getTokenLargestAccounts",
                    **{k: v for k, v in holders.items() if k not in ("status", "known_at")},
                )
            )
        section_facts: dict[str, Any] = (
            {"observation": "SECTION", "history_before": "UNKNOWN"}
            if follow.join.get("status") == "POST_LAUNCH"
            else {}
        )
        seen: set[tuple[str, int]] = set()
        for trade in stream.trades:
            admitted = stream.admitted_at.get(trade.key(), trade.received_at)
            seen.add((trade.signature, trade.index))
            items.append(
                _observation(
                    "TRADE",
                    max(admitted, detected),
                    status="confirmed",
                    basis="MEASURED",
                    source="helius:logsSubscribe",
                    event_time=trade.event_time,
                    **_trade_facts(ts.trade_record(trade)),
                )
            )
        for record, known, purpose in follow.repairs:
            if (record["signature"], record["index"]) in seen:
                continue
            seen.add((record["signature"], record["index"]))
            items.append(
                _observation(
                    "TRADE",
                    max(known, detected),
                    status="confirmed",
                    basis="MEASURED",
                    source=f"helius:getTransaction:{purpose.lower()}",
                    event_time=_at(record["event_time"]),
                    **_trade_facts(record),
                )
            )
        for entry in stream.journal:
            if entry.get("kind") != "account" or entry.get("status") != "DECODED":
                continue
            received = _at(str(entry["received_at"]))
            items.append(
                _observation(
                    "CURVE_READ",
                    max(received, detected),
                    status="DECODED",
                    basis="MEASURED",
                    source="helius:accountSubscribe",
                    slot=entry["slot"],
                    virtual_quote_reserves=str(entry["state"][0]),
                    virtual_token_reserves=str(entry["state"][1]),
                    real_quote_reserves=str(entry["real"][0]),
                    real_token_reserves=str(entry["real"][1]),
                    complete=entry["complete"],
                    is_mayhem_mode=entry["mayhem"],
                )
            )
        for snap in feed.snapshots:
            if snap["mint"] != launch.mint or snap["grid"] != GRID_DECISION:
                continue
            at = _at(snap["at"])
            instants.append(
                {
                    "launch_id": ident,
                    "mint": launch.mint,
                    "at": snap["at"],
                    "eligible": bool(snap["eligible"]),
                    "reasons": list(snap["reasons"]),
                    "join": snap["join"],
                }
            )
            if snap["section"] is None or snap["pending"] or snap["coverage_from"] is None:
                continue
            if snap["gaps_in_section"]:
                continue
            start = _at(snap["coverage_from"])
            end = at - timedelta(seconds=margin_seconds)
            if end <= start:
                continue
            items.append(
                _observation(
                    "TRADE_COVERAGE",
                    at,
                    status="COVERED",
                    basis="DERIVED",
                    source="stream:reserve-chain",
                    start=start.isoformat(),
                    window_start=start.isoformat(),
                    end=end.isoformat(),
                    section=snap["section"],
                    join=snap["join"],
                    **section_facts,
                )
            )
        items.sort(key=lambda item: (item["known_at"], item["kind"]))
        launches.append(
            {
                "launch_id": ident,
                "run_id": run_id,
                "network": "mainnet-beta",
                "source": "PUMP_FUN",
                "curve_kind": "PUMP_BONDING_CURVE",
                "curve_account": launch.curve,
                "mint": launch.mint,
                "name": None,
                "symbol": None,
                "first_detected_at": detected.isoformat(),
                "first_signature": launch.creation_signature,
                "missing_at_detection": ["decimals", "supply"],
                "is_fixture": False,
                "observations": items,
            }
        )
    content: dict[str, Any] = {
        "format": BUNDLE_FORMAT,
        "source": {
            "discovery_schema": 3,
            "wallet_schema": None,
            "excluded": [] if any(f.security for f in feed.follows.values()) else ["mint_reads"],
        },
        "runs": [
            {
                "run_id": run_id,
                "label": label,
                "mode": "LIVE_OBSERVE",
                "is_fixture": False,
                "scope_start": started_at,
                "started_at": started_at,
                "stopped_at": ended_at,
                "stop_reason": stop_reason,
            }
        ],
        "launches": launches,
        "outcomes": [],
        "wallet": {"available": False},
    }
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {**content, "exported_at": ended_at or started_at, "content_sha256": digest}, instants


# -- replay -------------------------------------------------------------------------------


def _inputs(result: Mapping[str, Any]) -> list[tuple[int, str, dict[str, Any]]]:
    rows: list[tuple[int, str, dict[str, Any]]] = [
        (int(event["seq"]), "event", dict(event)) for event in result["events"]
    ]
    for follow in result["follows"]:
        for entry in follow.get("journal", []):
            rows.append((int(entry["seq"]), str(follow["launch"]["mint"]), dict(entry)))
    rows.sort(key=lambda row: row[0])
    return rows


def replay(
    result: Mapping[str, Any],
    *,
    entry_quote_lamports: int = ENTRY_QUOTE_LAMPORTS,
    selection_rules: str | None = None,
) -> PilotFeed:
    """Rebuild the feed from a run's journal: every input at its recorded
    instant and in its recorded order, nothing decided anew. The selection
    rules are the plan's (v1 when it names none) unless `selection_rules`
    asks how other rules would have judged the same recorded screens."""
    plan = result.get("plan") or {}
    limits = plan.get("limits") or {}
    recorded = (limits.get("selection") or {}).get("rules", SELECTION_RULES_V1)
    feed = PilotFeed(
        started_at=_at(result["feed_started_at"]),
        entry_quote_lamports=entry_quote_lamports,
        history=[Launch(**item) for item in plan.get("history") or []],
        carry=carried_launches(plan),
        # v1 plans (PILOT_01) joined at creation and carry no such key
        creation_join=bool(limits.get("creation_join", True)),
        run_seconds=result.get("feed_run_seconds"),
        max_follows=int(limits.get("max_follows", 4)),
        min_remaining_seconds=float(limits.get("min_remaining_to_follow_seconds", 240.0)),
        selection_rules=selection_rules or str(recorded),
    )
    for seq, source, entry in _inputs(result):
        if source == "event":
            at = _at(entry["at"])
            feed.advance(at)
            kind = entry["kind"]
            feed.seq = seq - 1
            if kind == "detect":
                feed.detect(
                    Launch(**entry["launch"]), at, follow=entry["follow"], reason=entry["reason"]
                )
            elif kind == "release":
                feed.release(entry["mint"], entry["reason"], at)
            elif kind == "follow":
                feed.start_follow(entry["mint"], at)
            elif kind == "unchoose":
                feed.unchoose(entry["mint"], at, entry["reason"])
            elif kind == "read_requested":
                feed.requested(ReadRequest.of(entry["request"]), at)
            elif kind == "read_skipped":
                feed.skipped(ReadRequest.of(entry["request"]), at, entry["reason"])
            elif kind == "read_done":
                feed.read_done(
                    ReadRequest.of(entry["request"]), entry["outcome"], entry["answer"], at
                )
            elif kind == "end":
                feed.finish(at, entry["reason"])
            else:
                raise ValueError(f"unknown journal event {kind}")
            continue
        received = entry.get("received_at")
        if received is None:
            continue
        at = _at(received)
        feed.advance(at)
        feed.seq = max(feed.seq, seq)
        if entry["kind"] == "logs" and isinstance(entry.get("raw"), Mapping):
            feed.logs(source, entry["raw"], at, seq=seq)
        elif entry["kind"] == "account" and isinstance(entry.get("data"), str):
            feed.account(
                source,
                entry["data"],
                int(entry["slot"]),
                at,
                seq=seq,
                lamports=entry.get("lamports"),
            )
    return feed


def pacing_trace(result: Mapping[str, Any], *, selection_rules: str) -> dict[str, Any]:
    """Offline (RH-LIQUID-MARKET-PAPER-PILOT-03): when a feed under
    `selection_rules` would have asked for screens, and how many candidates
    each would have held, on a run's *recorded* detection timeline (and its
    plan's history), second by second up to the recorded end. No market
    answer is invented: every screen is answered `NOT_AVAILABLE_OFFLINE`, so
    no candidate is judged and nothing leaves the pool on a measurement. What
    the screens would have found is not part of this trace."""
    plan = result.get("plan") or {}
    limits = plan.get("limits") or {}
    started = _at(result["feed_started_at"])
    feed = PilotFeed(
        started_at=started,
        history=[Launch(**item) for item in plan.get("history") or []],
        carry=carried_launches(plan),
        creation_join=False,
        run_seconds=result.get("feed_run_seconds"),
        max_follows=int(limits.get("max_follows", 4)),
        min_remaining_seconds=float(limits.get("min_remaining_to_follow_seconds", 240.0)),
        selection_rules=selection_rules,
    )
    detections = sorted(
        (_at(e["at"]), Launch(**e["launch"])) for e in result["events"] if e["kind"] == "detect"
    )
    ends = [_at(e["at"]) for e in result["events"] if e["kind"] == "end"]
    end = ends[-1] if ends else max([started, *(at for at, _ in detections)])
    screens: list[dict[str, Any]] = []
    index, now = 0, started
    while now <= end:
        while index < len(detections) and detections[index][0] <= now:
            at, launch = detections[index]
            feed.detect(launch, at, follow=False, reason="POOLED")
            index += 1
        feed.advance(now)
        for request in feed.wanted_reads(now):
            if request.purpose != SCREEN:
                continue
            feed.requested(request, now)
            screens.append(
                {
                    "at_seconds": round((now - started).total_seconds(), 1),
                    "candidates": len(request.accounts or ()) // 2,
                }
            )
            feed.read_done(request, "NOT_AVAILABLE_OFFLINE", None, now)
        now += timedelta(seconds=1)
    left = MAX_SCREEN_READS - feed.screens_requested
    return {
        "rules": selection_rules,
        "observed_seconds": round((end - started).total_seconds(), 1),
        "detections": len(detections),
        "history": len(plan.get("history") or []),
        "screens": screens,
        "screens_left": left,
        "next_screen_at_seconds": (
            None
            if left == 0 or selection_rules == SELECTION_RULES_V1
            else round((feed.next_screen_at() - started).total_seconds(), 1)
        ),
        "market_answers": "NONE: screens unanswered offline; findings UNKNOWN",
    }


def judgement_trace(result: Mapping[str, Any], *, selection_rules: str) -> dict[str, Any]:
    """Offline: the run's recorded screens (their requests and answers, at
    their recorded instants) judged under `selection_rules`: which candidates
    would have left the pool, and which a next screen would have read first."""
    feed = replay(result, selection_rules=selection_rules)
    # the first instant a next screen could judge the newest one's candidates again
    newest = _at(feed.screens[-1]["at"]) if feed.screens else feed.now
    at = max(feed.now, newest + timedelta(seconds=MIN_BASELINE_SECONDS))
    ranked = sorted(
        (tier, c) for c in feed.pool.values() if (tier := feed._tier(c, at)) is not None
    )
    liquid: list[dict[str, Any]] = []
    for candidate in feed.pool.values():
        curve = candidate.screens[-1].get("curve") if candidate.screens else None
        if isinstance(curve, Mapping) and int(curve["real_sol"]) >= MIN_LIQUIDITY_LAMPORTS:
            liquid.append(
                {
                    "mint": candidate.launch.mint,
                    "origin": candidate.origin,
                    "real_sol_lamports": int(curve["real_sol"]),
                    "age_at_screen_seconds": round(
                        (_at(candidate.screens[-1]["at"]) - candidate.detected).total_seconds()
                    ),
                    "state": candidate.state,
                    "next_screen_place": next(
                        (i + 1 for i, (_, c) in enumerate(ranked) if c is candidate), None
                    ),
                    "early_recheck": feed._early_recheck(candidate, at),
                }
            )
    return {
        "rules": selection_rules,
        "screens": len(feed.screens),
        "next_screen_ranked_at_seconds": round((at - feed.started_at).total_seconds(), 1),
        "states": dict(sorted(Counter(c.state for c in feed.pool.values()).items())),
        "measured_liquid": liquid,
        "next_screen_tiers": dict(sorted(Counter(str(t[0]) for t, _ in ranked).items())),
    }


__all__ = [
    "MAX_TOP10_SHARE",
    "SELECTION_RULES",
    "Candidate",
    "holder_read_facts",
    "screen_facts",
    "FILL_DELAY_SECONDS",
    "FOLLOW_SECONDS",
    "GRID_SECONDS",
    "JOINED",
    "Follow",
    "Launch",
    "PilotFeed",
    "ReadRequest",
    "evidence_bundle",
    "interval_listing",
    "launch_id",
    "judgement_trace",
    "pacing_trace",
    "replay",
]
