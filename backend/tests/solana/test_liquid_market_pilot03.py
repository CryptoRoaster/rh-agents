"""RH-LIQUID-MARKET-PAPER-PILOT-03: paced, prioritised post-launch selection.

PILOT_02 spent its five screens in four minutes (an illiquid history
candidate made every screen ready) and never looked again at the one curve
that had the liquidity, because it was below the age floor when read. These
tests pin the fix on SYNTHETIC curves (made-up, never on any chain): the
pacing, the targeted re-check, the pool exits, the priority, the unchanged
security and budget, and replay equivalence for both rule versions.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live.fixture import key
from src.solana.programs import PUMP_FUN_PROGRAM
from tests.solana.pilot_support import T0, Curve, at, ata, mint_account, sol_text
from tests.solana.test_trade_stream import START, _account

SOL = 1_000_000_000
# real SOL (lamports) of a curve at a run second; None: the account is gone
Path_ = Callable[[float], int | None]


def _state(real: int) -> tuple[int, int]:
    virtual = START[0] + real
    return virtual, START[0] * START[1] // virtual


class Market:
    """SYNTHETIC launches and what a screen would read of them at any second."""

    def __init__(self) -> None:
        self.launches: list[tuple[float, pf.Launch, str]] = []  # detected, launch, origin
        self.paths: dict[str, Path_] = {}
        self.authority: dict[str, str | None] = {}
        self.mayhem: dict[str, bool] = {}

    def add(
        self,
        name: str,
        detected: float,
        path: Path_,
        *,
        stated: int = 0,
        origin: str = "RUN",
        authority: str | None = None,
        mayhem: bool = False,
    ) -> pf.Launch:
        curve = Curve(name)
        launch = pf.Launch(
            mint=curve.mint,
            curve=curve.curve,
            creation_signature=key(f"{name}-creation"),
            detected_at=at(detected).isoformat(),
            creator=key(f"{name}-creator"),
            v_sol_at_detection=sol_text(START[0] + stated) if origin == "RUN" else None,
        )
        self.launches.append((detected, launch, origin))
        self.paths[launch.mint] = path
        self.authority[launch.mint] = authority
        self.mayhem[launch.mint] = mayhem
        return launch

    def screen(self, request: pf.ReadRequest, seconds: float) -> dict[str, Any]:
        accounts = list(request.accounts or ())
        values: list[Any] = []
        for index in range(0, len(accounts), 2):
            mint = accounts[index]
            real = self.paths[mint](seconds)
            if real is None:
                values += [None, None]
                continue
            values.append(mint_account(authority=self.authority[mint]))
            data = _account(_state(real), mayhem=self.mayhem[mint])
            values.append({"owner": PUMP_FUN_PROGRAM, "lamports": 1, "data": data})
        return {"slot": 9_000 + int(seconds), "accounts": values}

    def holders(self, request: pf.ReadRequest) -> dict[str, Any]:
        launch = next(item for _, item, _ in self.launches if item.mint == request.mint)
        rows = [{"address": ata(launch.curve, launch.mint), "amount": str(700 * 10**12)}]
        rows += [
            {"address": ata(key(f"holder-{i}"), launch.mint), "amount": str(10**13)}
            for i in range(10)
        ]
        return {"slot": 9_999, "accounts": rows}


def drive(
    market: Market,
    *,
    rules: str = pf.SELECTION_RULES,
    until: float = 1_800.0,
    run_seconds: float = 1_800.0,
) -> tuple[pf.PilotFeed, list[tuple[float, pf.ReadRequest]]]:
    """The live run's selection loop, second by second: detections pooled,
    every wanted selection read answered half a second later, chosen curves
    followed (and released at once: these tests are about the selection)."""
    history = [launch for _, launch, origin in market.launches if origin == "HISTORY"]
    feed = pf.PilotFeed(
        started_at=T0,
        history=history,
        run_seconds=run_seconds,
        min_remaining_seconds=sp.MIN_REMAINING_TO_FOLLOW_SECONDS,
        selection_rules=rules,
    )
    pending = sorted(
        ((d, launch) for d, launch, origin in market.launches if origin == "RUN"),
        key=lambda item: item[0],
    )
    reads: list[tuple[float, pf.ReadRequest]] = []
    seconds = 0.0
    while seconds <= until:
        while pending and pending[0][0] <= seconds:
            detected, launch = pending.pop(0)
            feed.detect(launch, at(detected), follow=False, reason="POOLED")
        feed.advance(at(seconds))
        for mint, reason in feed.due_releases(at(seconds)):
            feed.release(mint, reason, at(seconds))
        for request in feed.wanted_reads(at(seconds)):
            if request.purpose not in pf.SELECTION_PURPOSES:
                continue
            reads.append((seconds, request))
            feed.requested(request, at(seconds))
            answer = (
                market.screen(request, seconds)
                if request.purpose == pf.SCREEN
                else market.holders(request)
            )
            feed.read_done(request, "ANSWERED", answer, at(seconds + 0.5))
        for launch in feed.due_follows():
            feed.start_follow(launch.mint, at(seconds + 0.5))
            feed.release(launch.mint, "TEST_SELECTION_ONLY", at(seconds + 0.5))
        seconds += 1.0
    return feed, reads


def screens(reads: list[tuple[float, pf.ReadRequest]]) -> list[tuple[float, pf.ReadRequest]]:
    return [(s, r) for s, r in reads if r.purpose == pf.SCREEN]


def mints_of(request: pf.ReadRequest) -> list[str]:
    return list(request.accounts or ())[0::2]


def growing(start: int, per_second: int) -> Path_:
    return lambda s: start + int(per_second * s)


def busy_below_floor(market: Market, count: int, every: float = 6.0) -> None:
    """Launches all run long, trading (reserves move) but never near 1 SOL."""
    for i in range(count):
        market.add(f"busy-{i}", 1.0 + every * i, growing(300_000_000 + i, 50_000), stated=i)


# -- pacing ---------------------------------------------------------------------------


def test_screens_are_paced_over_the_run_and_never_spent_in_its_first_minutes() -> None:
    market = Market()
    busy_below_floor(market, 290)
    feed, reads = drive(market)
    times = [s for s, _ in screens(reads)]
    assert len(times) == pf.MAX_SCREEN_READS == 5
    assert times[0] >= pf.FIRST_SCREEN_SECONDS
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    spacing = (1_800 - pf.FIRST_SCREEN_SECONDS - pf.OBSERVATION_RESERVE_SECONDS) / 4
    assert all(gap >= spacing - 1 for gap in gaps), gaps
    # the last screen leaves a full follow before the end
    assert times[-1] <= 1_800 - pf.OBSERVATION_RESERVE_SECONDS + 1
    assert feed.screens_requested <= pf.MAX_SCREEN_READS
    # PILOT_02's rules on the same market: all five screens in the first minutes
    _, old = drive(market, rules=pf.SELECTION_RULES_V1)
    old_times = [s for s, _ in screens(old)]
    assert len(old_times) == 5 and old_times[-1] < 400


def test_young_launches_alone_never_spend_a_screen() -> None:
    market = Market()
    market.add("young", 300.0, growing(2 * SOL, 1_000), stated=SOL)
    feed, reads = drive(market, until=419)  # the first slot passed; only a young launch
    assert screens(reads) == [] and feed.screens_requested == 0
    _, reads = drive(market, until=421)  # past the floor: now it is worth a screen
    assert [s for s, _ in screens(reads)] == [420.0]


def test_a_late_follow_respaces_the_remaining_screens() -> None:
    feed = pf.PilotFeed(started_at=T0, run_seconds=1_800.0)
    feed.last_screen_requested, feed.screens_requested = at(900), 3
    # two left, window up to 1 200 s: 150 s apart, never below the minimum
    assert feed.next_screen_at() == at(1_050)
    feed.last_screen_requested = at(1_190)
    assert feed.next_screen_at() == at(1_190 + pf.SCREEN_INTERVAL_SECONDS)


# -- the targeted re-check after the age floor --------------------------------------------


def test_a_launch_liquid_below_the_floor_is_rechecked_as_soon_as_it_crosses_it() -> None:
    market = Market()
    market.add("early", 1.0, growing(400_000_000, 10_000), stated=0)
    late = market.add("late-liquid", 100.0, growing(1_200_000_000, 2_000_000), stated=0)
    feed, reads = drive(market, until=400)
    first, second = screens(reads)[:2]
    assert first[0] == pf.FIRST_SCREEN_SECONDS and late.mint in mints_of(first[1])
    judged = feed.screens[0]["judged"][late.mint]
    assert judged["code"] == "AGE_BELOW_FLOOR"
    # past the floor (220 s) and a minute after the first screen: re-checked,
    # long before the next paced screen, and read first
    assert second[0] == pf.FIRST_SCREEN_SECONDS + pf.SCREEN_INTERVAL_SECONDS
    assert second[0] < 435  # the next paced screen
    assert mints_of(second[1])[0] == late.mint
    assert feed.pool[late.mint].selection is not None  # it passed and was chosen
    assert [r.purpose for _, r in reads].count(pf.HOLDERS) == 1


def test_the_early_recheck_never_takes_the_last_screen() -> None:
    feed = pf.PilotFeed(started_at=T0, run_seconds=1_800.0)
    feed.screens_requested = pf.MAX_SCREEN_READS - 1
    assert pf.MAX_SCREEN_READS - feed.screens_requested < pf.EARLY_RECHECK_MIN_SCREENS_LEFT


# -- illiquid, inactive and history candidates ------------------------------------------


def test_illiquid_and_inactive_candidates_leave_the_pool() -> None:
    market = Market()
    dead = market.add("dead", 1.0, lambda s: 50_000_000)
    stale = market.add("stale", 2.0, lambda s: 500_000_000)  # never trades again
    alive = market.add("alive", 3.0, growing(500_000_000, 100_000))
    feed, reads = drive(market, until=1_000)
    first, second, third = (r for _, r in screens(reads)[:3])
    assert feed.pool[dead.mint].state == "REJECTED:ILLIQUID"
    assert dead.mint in mints_of(first) and dead.mint not in mints_of(second)
    assert feed.pool[stale.mint].state == "REJECTED:INACTIVE"
    assert stale.mint in mints_of(second) and stale.mint not in mints_of(third)
    assert feed.pool[alive.mint].state == "POOLED" and alive.mint in mints_of(third)
    assert feed.screens[0]["left_pool"] == {"ILLIQUID": 1}


def test_a_history_candidate_below_the_floor_is_read_once() -> None:
    market = Market()
    old = market.add("old", -7_200.0, growing(600_000_000, 100_000), origin="HISTORY")
    market.add("run", 1.0, growing(300_000_000, 100_000))
    feed, reads = drive(market, until=700)
    first, second = (r for _, r in screens(reads)[:2])
    assert mints_of(first)[0] == old.mint  # history first among unscreened launches
    assert old.mint not in mints_of(second)
    assert feed.pool[old.mint].state == "REJECTED:HISTORY_BELOW_LIQUIDITY"


def test_a_young_mayhem_or_minting_launch_is_refused_at_its_first_screen() -> None:
    market = Market()
    market.add("anchor", 1.0, growing(300_000_000, 100_000))
    mayhem = market.add("mayhem", 100.0, growing(2 * SOL, 1_000), mayhem=True)
    minting = market.add("minting", 101.0, growing(2 * SOL, 1_000), authority=key("minter"))
    gone = market.add("lagging", 102.0, lambda s: None)
    feed, _ = drive(market, until=200)
    assert feed.pool[mayhem.mint].state == "REJECTED:MAYHEM_CURVE"
    assert feed.pool[minting.mint].state == "REJECTED:MINT_AUTHORITY_PRESENT"
    # a missing account below the floor may still be lagging: it waits
    assert feed.pool[gone.mint].state == "POOLED"


# -- priority -------------------------------------------------------------------------


def test_a_screen_reads_the_most_liquid_candidates_first_and_at_most_fifty() -> None:
    market = Market()
    for i in range(70):
        market.add(f"crowd-{i}", 1.0 + i, growing(200_000_000, 1_000 + i), stated=i * 1_000_000)
    # liquid, but below its detection claim: no net inflow yet; then it grows
    rich = market.add("rich", 2.0, growing(1_500_000_000, 2_000_000), stated=3 * SOL)
    feed, reads = drive(market, until=440)
    first, second = (r for _, r in screens(reads)[:2])
    assert len(mints_of(first)) == pf.SCREEN_MAX_CANDIDATES
    # unscreened past the floor: by the liquidity PumpPortal stated, most first
    assert mints_of(first)[0] == rich.mint
    crowd = mints_of(first)[1:]
    values = [pf._lamports(feed.pool[m].launch.v_sol_at_detection) or 0 for m in crowd]
    assert values == sorted(values, reverse=True)
    assert feed.screens[0]["judged"][rich.mint]["code"] == "NO_NET_INFLOW"
    # a measured liquid curve heads the next screen, ahead of every unscreened launch
    assert mints_of(second)[0] == rich.mint
    assert feed.screens[1]["chosen"] == rich.mint


# -- security and budget stay as they were ----------------------------------------------


def test_the_security_conditions_and_floors_are_unchanged() -> None:
    terms = sp.PAPER_TERMS["security_required"]
    assert terms == {
        "atlas_verdict": "CLEAR",
        "domains_pass": ["contract_integrity", "holder_integrity"],
        "max_top10_share_excl_curve": "0.35",
        "min_real_sol_lamports": 1_000_000_000,
    }
    assert pf.MIN_LIQUIDITY_LAMPORTS == SOL and pf.MIN_NET_INFLOW_LAMPORTS == SOL // 10
    assert pf.MIN_CANDIDATE_AGE_SECONDS == 120.0 and str(pf.MAX_TOP10_SHARE) == "0.35"
    # a pool exit never lets a candidate pass: it is only not read again
    assert not pf.LEAVES_POOL & {"PASSED"}


def test_a_screen_without_an_answer_never_chooses() -> None:
    market = Market()
    market.add("liquid", 1.0, growing(3 * SOL, 1_000_000), stated=0)
    feed = pf.PilotFeed(started_at=T0, run_seconds=1_800.0)
    _, launch, _ = market.launches[0]
    feed.detect(launch, at(1), follow=False, reason="POOLED")
    feed.advance(at(180))
    (request,) = feed.wanted_reads(at(180))
    feed.requested(request, at(180))
    feed.read_done(request, "TIMEOUT", None, at(181))
    assert feed.pool[launch.mint].state == "POOLED" and feed.due_follows() == []


def test_the_budget_is_pilot_02s() -> None:
    limits = sp.limits_document()
    assert limits["max_http_reads"] == 12 and sp.MAX_RESERVED_CREDITS == 321
    assert limits["run_seconds"] == 1_800 and limits["max_concurrent_curves"] == 1
    assert limits["max_messages"] == 10_000 and limits["max_bytes"] == 10_000_000
    assert limits["reconnects"] == 0 and sp.CONSUMER.value == "MONITORING"
    selection = limits["selection"]
    assert selection["rules"] == pf.SELECTION_RULES == "post-launch-selection-v2"
    assert selection["max_screen_reads"] == 5 and selection["max_holder_reads"] == 4
    assert selection["screen_max_candidates"] == 50
    # the paced window fits the run: five screens, then a full follow
    assert pf.FIRST_SCREEN_SECONDS + pf.OBSERVATION_RESERVE_SECONDS < limits["run_seconds"]


# -- replay and the offline reproduction of PILOT_02 ----------------------------------------


def _result(feed: pf.PilotFeed, rules: str, history: list[pf.Launch]) -> dict[str, Any]:
    follows = sorted(feed.follows.values(), key=lambda f: f.number)
    return json.loads(
        json.dumps(
            {
                "feed_started_at": feed.started_at.isoformat(),
                "feed_run_seconds": 1_800.0,
                "plan": {
                    "limits": {"creation_join": False, "selection": {"rules": rules}},
                    "history": [vars(h) for h in history],
                },
                "events": feed.events,
                "follows": [feed.follow_report(f) for f in follows],
            },
            default=str,
        )
    )


@pytest.mark.parametrize("rules", sorted(pf.SELECTION_VERSIONS))
def test_a_run_replays_under_its_own_rules(rules: str) -> None:
    market = Market()
    busy_below_floor(market, 40)
    market.add("dead", 1.5, lambda s: 10_000_000)
    market.add("hist", -3_600.0, growing(400_000_000, 1_000), origin="HISTORY")
    feed, _ = drive(market, rules=rules, until=900)
    feed.finish(feed.now, "TEST_END")
    history = [launch for _, launch, origin in market.launches if origin == "HISTORY"]
    result = _result(feed, rules, history)
    again = pf.replay(result)
    assert again.selection_rules == rules
    assert again.digest() == feed.digest()


def pilot02_like() -> tuple[Market, dict[str, Any]]:
    """PILOT_02's shape on SYNTHETIC curves: a history candidate below the
    floor, launches every few seconds, one liquid at 94 s; driven under v1
    until its five screens are spent, as the real run was."""
    market = Market()
    market.add("hist", -15_400.0, lambda s: 570_716_138, origin="HISTORY")
    for i in range(38):
        market.add(f"p2-{i}", 2.0 + 6.3 * i, growing(10_000_000 + i, 100), stated=i)
    market.add("p2-liquid", 148.0, growing(1_400_000_000, 1_000_000), stated=400_000_000)
    feed, _ = drive(market, rules=pf.SELECTION_RULES_V1, until=243)
    feed.finish(at(243), "SELECTION_EXHAUSTED")
    history = [launch for _, launch, origin in market.launches if origin == "HISTORY"]
    return market, _result(feed, pf.SELECTION_RULES_V1, history)


def test_pilot02_reproduced_offline_shows_the_fix_without_new_market_data() -> None:
    _, result = pilot02_like()
    v1 = pf.pacing_trace(result, selection_rules=pf.SELECTION_RULES_V1)
    v2 = pf.pacing_trace(result, selection_rules=pf.SELECTION_RULES)
    assert [s["at_seconds"] for s in v1["screens"]] == [0.0, 60.0, 120.0, 180.0, 240.0]
    assert v1["screens_left"] == 0
    assert [s["at_seconds"] for s in v2["screens"]] == [pf.FIRST_SCREEN_SECONDS]
    assert v2["screens_left"] == 4 and v2["next_screen_at_seconds"] == 435.0
    assert v2["market_answers"].startswith("NONE")
    # the recorded answers judged under v2, at their recorded instants
    judged = pf.judgement_trace(result, selection_rules=pf.SELECTION_RULES)
    assert judged["states"]["REJECTED:HISTORY_BELOW_LIQUIDITY"] == 1
    (liquid,) = judged["measured_liquid"]
    assert liquid["next_screen_place"] == 1 and liquid["early_recheck"] is True
    # the recorded run itself still replays under its own (v1) rules
    assert pf.replay(result).selection_rules == pf.SELECTION_RULES_V1


def test_the_reproduce_command_checks_the_plan_and_replays(tmp_path: Path) -> None:
    _, result = pilot02_like()
    plan = {
        "limits": result["plan"]["limits"],
        "history": result["plan"]["history"],
        "paper": {"entry_lamports": pf.ENTRY_QUOTE_LAMPORTS},
        "run_id": "00000000-0000-4000-8000-000000000303",
    }
    result = {**result, "label": "SYNTHETIC", "plan": {**plan, "digest": sp._digest(plan)}}
    report = sp.reproduction(result)
    assert report["recorded_rules"] == pf.SELECTION_RULES_V1
    assert set(report["pacing"]) == set(pf.SELECTION_VERSIONS)
    tampered = {**result, "plan": {**result["plan"], "history": []}}
    with pytest.raises(sp.PilotRefused, match="PLAN_DIGEST_MISMATCH"):
        sp.reproduction(tampered)


# -- history carried by a plan ------------------------------------------------------------


def test_a_plan_carries_only_measured_liquid_moving_history(tmp_path: Path) -> None:
    market = Market()
    kinds = {
        "liquid": [(0, 700_000_000), (240, 750_000_000)],
        "richer": [(0, 900_000_000)],
        "illiquid": [(0, 40_000_000)],
        "stale": [(0, 600_000_000), (240, 600_000_000)],
        "mayhem": [(0, 2 * SOL)],
        "unscreened": [],
    }
    launches = {
        name: market.add(name, 0.0, lambda s: None, mayhem=name == "mayhem") for name in kinds
    }
    events: list[dict[str, Any]] = [
        {"kind": "detect", "at": at(0).isoformat(), "launch": vars(launch)}
        for launch in launches.values()
    ]
    for seconds in (100, 340):
        screened = [
            (n, real) for n, rows in kinds.items() for t, real in rows if t + 100 == seconds
        ]
        accounts: list[str] = []
        values: list[Any] = []
        for name, real in screened:
            launch = launches[name]
            accounts += [launch.mint, launch.curve]
            data = _account(_state(real), mayhem=name == "mayhem")
            values += [mint_account(), {"owner": PUMP_FUN_PROGRAM, "lamports": 1, "data": data}]
        events.append(
            {
                "kind": "read_done",
                "at": at(seconds).isoformat(),
                "request": {"purpose": pf.SCREEN, "accounts": accounts},
                "outcome": "ANSWERED",
                "answer": {"slot": 1, "accounts": values},
            }
        )
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"events": events, "plan": {"history": []}}), encoding="utf-8")
    history = sp.history_from_results([path])
    assert [item["mint"] for item in history] == [
        launches["richer"].mint,
        launches["liquid"].mint,
    ]
    assert all(set(item) == sp.HISTORY_KEYS for item in history)
