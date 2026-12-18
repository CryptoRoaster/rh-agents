"""The stream paper pilot's causal state (RH-STREAM-PAPER-PILOT-01): pure, no I/O.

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
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import NAMESPACE_URL, uuid5

from src.solana import transactions as tx
from src.solana.live import streamdiag
from src.solana.live import tradestream as ts

RULES: Final = "stream-pilot-feed-v1"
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

    def as_json(self) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v is not None}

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


class PilotFeed:
    """Everything the pilot knows, fed in receipt order; see the module text."""

    def __init__(
        self,
        *,
        started_at: datetime,
        entry_quote_lamports: int = ENTRY_QUOTE_LAMPORTS,
        grid_seconds: float = GRID_SECONDS,
        fill_delay_seconds: float = FILL_DELAY_SECONDS,
    ) -> None:
        if not 0 < fill_delay_seconds < grid_seconds:
            raise ValueError("the fill instant lies between two decision instants")
        self.started_at = started_at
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
        section = stream.current_section
        in_section = (
            0 if section is None else sum(stream.metrics.gaps.values()) - section["gaps_at_open"]
        )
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

    def logs(self, mint: str, result: Mapping[str, Any], at: datetime, *, seq: int) -> None:
        at = self._time(at)
        follow = self.follows[mint]
        self.last_frame_at = at
        fresh = follow.stream.accept(result, at, seq=seq)
        for trade in fresh:
            follow.mayhem = follow.mayhem or trade.mayhem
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
        if status not in JOINED and not status.startswith("PARTIAL"):
            follow.join = {"status": "PARTIAL:RELEASED_BEFORE_PROOF", "known_at": at.isoformat()}

    def requested(self, request: ReadRequest, at: datetime) -> None:
        at = self._time(at)
        self._event("read_requested", at, request=request.as_json())
        self.follows[request.mint].requested.add(request.key)

    def skipped(self, request: ReadRequest, at: datetime, reason: str) -> None:
        """A read the run could not send (budget, cap, stop): the gap stays unproven."""
        at = self._time(at)
        self._event("read_skipped", at, request=request.as_json(), reason=reason)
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
        margin = timedelta(seconds=FINALIZED_MARGIN_SECONDS)
        for follow in sorted(self.active(), key=lambda f: f.number):
            mint = follow.launch.mint

            def add(request: ReadRequest, f: Follow = follow) -> None:
                if request.key not in f.requested:
                    wanted.append(request)

            if now >= follow.subscribed_at + timedelta(seconds=JOIN_DELAY_SECONDS):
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
            "journal": follow.stream.journal,
        }

    def digest(self) -> str:
        """What two drives of the same inputs must agree on."""
        return _digest(
            {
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
        "source": {"discovery_schema": 3, "wallet_schema": None, "excluded": ["mint_reads"]},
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
) -> PilotFeed:
    """Rebuild the feed from a run's journal: every input at its recorded
    instant and in its recorded order, nothing decided anew."""
    feed = PilotFeed(
        started_at=_at(result["feed_started_at"]), entry_quote_lamports=entry_quote_lamports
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


__all__ = [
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
    "replay",
]
