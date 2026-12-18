"""The stream paper pilot's causal state (`src.solana.live.pilotfeed`), offline.

SYNTHETIC curves (`pilot_support`): made-up trades in the real pump.fun event
layout, labelled, never on any chain. Nothing is sent anywhere.
"""

import json
from datetime import datetime, timedelta
from typing import Any

from src.solana.live import pilotfeed as pf
from src.solana.live import tradestream as ts
from tests.solana.pilot_support import T0, Curve, Trade, at, note


class Drive:
    """Feeds one curve as the live run would: advance, then the input."""

    def __init__(self, curve: Curve, detected: float = 0.5) -> None:
        self.curve = curve
        self.creation = curve.trade(at(-1), trader="creator", label=f"{curve.name}-create")
        self.feed = pf.PilotFeed(started_at=T0)
        self.feed.advance(at(detected))
        self.follow = self.feed.detect(
            curve.launch(self.creation, at(detected)), at(detected), follow=True, reason="FOLLOWED"
        )
        self.answers: dict[str, dict[str, Any]] = {
            self.creation.signature: curve.creation_answer(self.creation)
        }
        self.listings: dict[tuple[str | None, str | None], list[dict[str, Any]]] = {}
        self.reads: list[pf.ReadRequest] = []

    def logs(self, trade: Trade, seconds: float) -> None:
        self.feed.advance(at(seconds))
        self.feed.logs(self.curve.mint, trade.note(), at(seconds), seq=self.feed.next_seq())

    def account(self, seconds: float, *, mayhem: bool = False) -> None:
        self.feed.advance(at(seconds))
        self.feed.account(
            self.curve.mint,
            self.curve.account(mayhem=mayhem),
            self.curve.slot,
            at(seconds),
            seq=self.feed.next_seq(),
        )

    def policy(self, seconds: float, *, answer_after: float = 0.5) -> None:
        now = at(seconds)
        self.feed.advance(now)
        for mint, reason in self.feed.due_releases(now):
            self.feed.release(mint, reason, now)
        for request in self.feed.wanted_reads(now):
            self.reads.append(request)
            self.feed.requested(request, now)
            done = now + timedelta(seconds=answer_after)
            self.feed.advance(done)
            if request.method == "getSignaturesForAddress":
                answer: Any = self.listings.get((request.before, request.until), [])
            else:
                answer = self.answers.get(str(request.signature))
            outcome = "ANSWERED" if answer is not None else "NOT_FOUND"
            self.feed.read_done(request, outcome, answer, done)

    def run(self, trades: list[tuple[Trade, float]], until: float) -> None:
        for trade, seconds in trades:
            self.logs(trade, seconds)
            self.policy(seconds + 0.1)
        self.policy(until)

    def decisions(self) -> list[dict[str, Any]]:
        return [s for s in self.feed.snapshots if s["grid"] == "DECISION"]

    def result(self) -> dict[str, Any]:
        follows = sorted(self.feed.follows.values(), key=lambda f: f.number)
        return json.loads(
            json.dumps(
                {
                    "feed_started_at": self.feed.started_at.isoformat(),
                    "events": self.feed.events,
                    "follows": [self.feed.follow_report(f) for f in follows],
                },
                default=str,
            )
        )


def _steady(
    curve: Curve, start: float, count: int, every: float = 5.0
) -> list[tuple[Trade, float]]:
    return [
        (curve.trade(at(start + i * every - 0.4), trader=f"t{i % 4}"), start + i * every)
        for i in range(count)
    ]


def _iso(seconds: float) -> str:
    return at(seconds).isoformat()


# -- the creation join -----------------------------------------------------------------


def test_a_seamless_start_joins_directly_and_only_from_its_proof() -> None:
    drive = Drive(Curve("direct"))
    drive.run(_steady(drive.curve, 2, 40), until=205)
    follow = drive.feed.follows[drive.curve.mint]
    assert follow.join["status"] == "JOINED_DIRECT"
    assert [r.purpose for r in drive.reads] == ["CREATION"]  # one control read only
    known = datetime.fromisoformat(follow.join["known_at"])
    assert at(20) <= known < at(23)
    decisions = drive.decisions()
    before = [s for s in decisions if datetime.fromisoformat(s["at"]) < known]
    after = [s for s in decisions if datetime.fromisoformat(s["at"]) >= known]
    assert before and after
    # earlier instants keep the coverage they had then: never re-labelled
    for snap in before:
        assert snap["join"] == "NOT_CHECKED"
        assert snap["coverage_from"] == _iso(2)  # the first trade's second (1) + 1
    for snap in after:
        assert snap["join"] == "JOINED_DIRECT"
        assert snap["coverage_from"] == _iso(-0.5)  # detection - 1 s
        assert snap["eligible"], snap["reasons"]
    # the creator's first buy is evidence, known from the read on
    assert [purpose for _, _, purpose in follow.repairs] == ["CREATION"]


def test_a_missed_trade_before_detection_is_listed_and_the_join_holds() -> None:
    curve = Curve("listed")
    drive = Drive(curve, detected=10.5)
    early = curve.trade(at(5), trader="early")  # before detection: never streamed
    trades = _steady(curve, 12, 30)
    first = trades[0][0]
    drive.listings[(first.signature, drive.creation.signature)] = [
        {
            "signature": early.signature,
            "slot": early.slot,
            "err": None,
            "blockTime": int(at(5).timestamp()),
        }
    ]
    drive.run(trades, until=170)
    follow = drive.feed.follows[curve.mint]
    assert [r.purpose for r in drive.reads] == ["CREATION", "JOIN_LISTING"]
    listing = drive.reads[1]
    assert (listing.before, listing.until) == (first.signature, drive.creation.signature)
    assert follow.join["status"] == "JOINED_LISTED"
    assert follow.join["missing_in_window"] == []
    # the listing waits until the first streamed trade is finalized
    assert datetime.fromisoformat(follow.join["known_at"]) >= at(12) + timedelta(seconds=40)


def test_a_missed_trade_after_detection_is_read_and_chained() -> None:
    curve = Curve("repaired")
    drive = Drive(curve, detected=0.5)
    missed = curve.trade(at(1), trader="fast")  # inside the window, not streamed
    trades = _steady(curve, 6, 30)
    first = trades[0][0]
    drive.answers[missed.signature] = curve.answer(missed)
    drive.listings[(first.signature, drive.creation.signature)] = [
        {"signature": missed.signature, "slot": missed.slot, "err": None, "blockTime": None}
    ]
    drive.run(trades, until=160)
    follow = drive.feed.follows[curve.mint]
    assert [r.purpose for r in drive.reads] == ["CREATION", "JOIN_LISTING", "JOIN_FETCH"]
    assert follow.join["status"] == "JOINED_REPAIRED"
    late = [s for s in drive.decisions() if s["join"] == "JOINED_REPAIRED"]
    assert late and all(s["coverage_from"] == _iso(-0.5) for s in late)
    assert {purpose for _, _, purpose in follow.repairs} == {"CREATION", "JOIN_FETCH"}


def test_too_many_missed_trades_stay_partial() -> None:
    curve = Curve("partial")
    drive = Drive(curve)
    missed = [curve.trade(at(1 + i * 0.1), trader=f"m{i}") for i in range(3)]
    trades = _steady(curve, 6, 25)
    drive.listings[(trades[0][0].signature, drive.creation.signature)] = [
        {"signature": m.signature, "slot": m.slot, "err": None, "blockTime": None}
        for m in reversed(missed)
    ]
    drive.run(trades, until=140)
    follow = drive.feed.follows[curve.mint]
    assert follow.join["status"] == "PARTIAL:MISSING_IN_WINDOW_EXCEEDS_LIMIT"
    assert all(s["coverage_from"] != _iso(-0.5) for s in drive.decisions())
    assert [r.purpose for r in drive.reads] == ["CREATION", "JOIN_LISTING"]


def test_a_skipped_read_and_an_early_release_stay_partial() -> None:
    drive = Drive(Curve("skipped"))
    trade = drive.curve.trade(at(2), trader="x")
    drive.logs(trade, 2.4)
    request = drive.feed.wanted_reads(at(21))[0]
    drive.feed.skipped(request, at(21), "READ_CAP")
    follow = drive.feed.follows[drive.curve.mint]
    assert follow.join["status"] == "PARTIAL:READ_READ_CAP"
    other = Drive(Curve("released"))
    other.feed.release(other.curve.mint, "STREAM_END", at(5))
    assert other.feed.follows[other.curve.mint].join["status"] == "PARTIAL:RELEASED_BEFORE_PROOF"


# -- gaps, Mayhem, releases ------------------------------------------------------------


def test_a_gap_inside_the_section_fails_closed() -> None:
    drive = Drive(Curve("gap"))
    drive.run(_steady(drive.curve, 2, 8), until=41)
    broken = drive.curve.trade(at(42), trader="x")
    bad = note(broken.label, broken.slot, [broken.payload[:60]])  # a cut TradeEvent: a gap
    drive.feed.advance(at(42.5))
    drive.feed.logs(drive.curve.mint, bad, at(42.5), seq=drive.feed.next_seq())
    drive.policy(60)
    after = [s for s in drive.decisions() if s["at"] >= _iso(45)]
    assert after and all(not s["eligible"] for s in after)
    assert all("GAP_IN_SECTION" in s["reasons"] for s in after)
    bundle, instants = pf.evidence_bundle(
        drive.feed, run_id="r", label="FIXTURE", started_at=_iso(0), ended_at=None, stop_reason=None
    )
    windows = [o for o in bundle["launches"][0]["observations"] if o["kind"] == "TRADE_COVERAGE"]
    assert all(o["known_at"] < _iso(45) for o in windows)  # no window after the gap
    assert not any(i["eligible"] for i in instants if i["at"] >= _iso(45))


def test_a_mayhem_curve_is_released_and_never_quoted() -> None:
    drive = Drive(Curve("mayhem"))
    trade = drive.curve.trade(at(2), trader="x", mayhem=True)
    drive.logs(trade, 2.3)
    drive.policy(2.5)
    follow = drive.feed.follows[drive.curve.mint]
    assert follow.mayhem and follow.release_reason == "MAYHEM_CURVE"
    drive.policy(60)
    assert all(s["quote"] is None for s in drive.feed.snapshots)
    assert not drive.feed.active() and drive.reads == []  # no read spent on it


def test_mayhem_mode_from_the_account_state_also_releases() -> None:
    drive = Drive(Curve("mayhem-account"))
    drive.account(3, mayhem=True)
    drive.policy(3.1)
    assert drive.feed.follows[drive.curve.mint].release_reason == "MAYHEM_CURVE"


def test_quiet_and_time_releases() -> None:
    quiet = Drive(Curve("quiet"))
    quiet.policy(pf.QUIET_RELEASE_SECONDS + 1)
    assert quiet.feed.follows[quiet.curve.mint].release_reason == "QUIET_NO_TRADE"
    busy = Drive(Curve("busy"))
    busy.run(_steady(busy.curve, 2, 125), until=pf.FOLLOW_SECONDS + 1)
    follow = busy.feed.follows[busy.curve.mint]
    assert follow.release_reason == "FOLLOW_TIME_REACHED"
    last = max(s["at"] for s in busy.feed.snapshots)
    assert last <= follow.released_at.isoformat()  # nothing snapshotted after


def test_the_fill_snapshot_carries_a_quote_five_seconds_after_its_decision() -> None:
    drive = Drive(Curve("fill"))
    drive.run(_steady(drive.curve, 2, 20), until=100)
    fills = {s["at"]: s for s in drive.feed.snapshots if s["grid"] == "FILL"}
    for decision in drive.decisions():
        fill = fills[(datetime.fromisoformat(decision["at"]) + timedelta(seconds=5)).isoformat()]
        assert fill["follow"] == decision["follow"]
    quoted = [s for s in fills.values() if s["quote"] is not None]
    assert quoted
    for snap in quoted:
        basis = snap["quote_basis"]
        state = ts.Reserves(*basis["virtual"])
        minimum, _, unit = ts.curve_quote(
            state=state,
            real_sol=basis["real"][0],
            real_token=basis["real"][1],
            fee_bps=basis["fee_bps"],
            creator_fee_bps=basis["creator_fee_bps"],
            side=ts.Side.BUY,
            amount=pf.ENTRY_QUOTE_LAMPORTS,
        )
        assert (str(minimum), unit) == (snap["quote"]["minimum_out"], "RAW_TOKEN")
        assert snap["quote"]["executable"] is False


# -- chain breaks ----------------------------------------------------------------------


def test_a_bridged_break_extends_the_coverage_back() -> None:
    curve = Curve("bridge")
    drive = Drive(curve)
    head = _steady(curve, 2, 6)
    missed = curve.trade(at(31), trader="lost")
    tail = _steady(curve, 33, 25)
    drive.answers[missed.signature] = curve.answer(missed)
    drive.listings[(tail[0][0].signature, head[-1][0].signature)] = [
        {"signature": missed.signature, "slot": missed.slot, "err": None, "blockTime": None}
    ]
    drive.run(head + tail, until=160)
    follow = drive.feed.follows[curve.mint]
    (item,) = follow.breaks.values()
    assert item["status"] == "BRIDGED"
    bridged = datetime.fromisoformat(item["known_at"])
    snaps = drive.decisions()
    assert any(s["coverage_from"] == _iso(-0.5) for s in snaps if s["at"] >= bridged.isoformat())
    # before the bridge was proven, the coverage started at the new section
    assert all(
        s["coverage_from"] != _iso(-0.5)
        for s in snaps
        if _iso(33) < s["at"] < bridged.isoformat() and s["section"] == 1
    )


def test_an_unlisted_break_stays_unbridged() -> None:
    curve = Curve("unbridged")
    drive = Drive(curve)
    head = _steady(curve, 2, 6)
    curve.trade(at(31), trader="lost")
    tail = _steady(curve, 33, 20)
    drive.run(head + tail, until=140)
    (item,) = drive.feed.follows[curve.mint].breaks.values()
    assert item["status"] == "UNBRIDGED:NO_MISSING_TRANSACTION_LISTED"


# -- replay ----------------------------------------------------------------------------


def test_the_journal_replays_to_the_same_state() -> None:
    curve = Curve("replay")
    drive = Drive(curve)
    missed = curve.trade(at(1), trader="fast")
    trades = _steady(curve, 6, 30)
    drive.answers[missed.signature] = curve.answer(missed)
    drive.listings[(trades[0][0].signature, drive.creation.signature)] = [
        {"signature": missed.signature, "slot": missed.slot, "err": None, "blockTime": None}
    ]
    drive.run(trades, until=170)
    drive.account(171)
    drive.feed.finish(at(172), "TEST_END")
    result = drive.result()
    again = pf.replay(result)
    assert again.digest() == drive.feed.digest()
    assert again.snapshots == json.loads(json.dumps(drive.feed.snapshots, default=str))
    one = pf.evidence_bundle(
        drive.feed, run_id="r", label="F", started_at=_iso(0), ended_at=_iso(172), stop_reason="x"
    )
    two = pf.evidence_bundle(
        again, run_id="r", label="F", started_at=_iso(0), ended_at=_iso(172), stop_reason="x"
    )
    assert one == two


def test_the_bundle_admits_trades_only_from_their_admission() -> None:
    drive = Drive(Curve("bundle"))
    drive.run(_steady(drive.curve, 2, 30), until=160)
    drive.feed.finish(at(161), "TEST_END")
    bundle, instants = pf.evidence_bundle(
        drive.feed, run_id="r", label="F", started_at=_iso(0), ended_at=_iso(161), stop_reason="x"
    )
    (launch,) = bundle["launches"]
    assert launch["launch_id"] == pf.launch_id(drive.curve.mint, "r")
    trades = [o for o in launch["observations"] if o["kind"] == "TRADE"]
    received = {
        t.signature: t.received_at for t in drive.feed.follows[drive.curve.mint].stream.received
    }
    for item in trades:
        signature = item["facts"]["signature"]
        if signature in received:
            assert item["known_at"] >= received[signature].isoformat()
        else:  # the creator's first buy: known from the creation read on
            assert item["source"] == "helius:getTransaction:creation"
            assert item["known_at"] >= _iso(20)
    assert {i["at"] for i in instants} == {s["at"] for s in drive.decisions()}
    for window in (o for o in launch["observations"] if o["kind"] == "TRADE_COVERAGE"):
        assert window["facts"]["end"] < window["known_at"]  # never past its instant
