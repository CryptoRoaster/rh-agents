"""The stream paper pilot's evaluation (`src.offline.streampaper`) on SYNTHETIC curves.

The feed is driven as the live run drives it (`test_stream_pilot_feed.Drive`);
its result document goes through all ten roles and the virtual book. Made-up
data (`pilot_support`), never on any chain; every figure here is a test of
the arithmetic, not a market observation.
"""

import json
import random
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.offline import streampaper
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live import tradestream as ts
from tests.solana.pilot_support import Curve, at
from tests.solana.test_stream_pilot_feed import Drive

RUN_ID = "00000000-0000-4000-8000-000000000201"


def _rising(drive: Drive, count: int = 110, *, end: float | None = None) -> None:
    """Buys from seven traders with growing size, one sell in six."""
    seconds = 2.0
    for i in range(count):
        buy = i % 6 != 5
        trade = drive.curve.trade(
            at(seconds - 0.4),
            trader=f"r{i % 7}",
            buy=buy,
            amount=200_000_000 + 7_000_000 * i if buy else 2_000_000_000_000,
        )
        drive.logs(trade, seconds)
        drive.policy(seconds + 0.1)
        seconds += 5
    drive.policy(end or seconds)


def _flat(drive: Drive, count: int = 60) -> None:
    seconds = 2.0
    for i in range(count):
        buy = i % 2 == 0
        last = drive.curve.trades[-1]
        amount = 300_000_000 if buy else last.pre[1] - last.post[1]  # sells what was bought
        trade = drive.curve.trade(at(seconds - 0.4), trader=f"f{i % 5}", buy=buy, amount=amount)
        drive.logs(trade, seconds)
        drive.policy(seconds + 0.1)
        seconds += 5
    drive.policy(seconds)


def _document(drive: Drive, *, finish: float | None = None) -> dict[str, Any]:
    end = finish if finish is not None else (drive.feed.now - at(0)).total_seconds() + 1
    drive.feed.finish(at(end), "TEST_END")
    plan = sp.build_plan(run_id=RUN_ID, fixture=True)
    document = sp.result_document(plan, sp.PilotOutcome(), drive.feed, approval_id="FIXTURE_EVAL")
    return json.loads(json.dumps(document, default=str))


@pytest.fixture(scope="module")
def rising() -> dict[str, Any]:
    drive = Drive(Curve("eval-rising"))
    _rising(drive)
    return _document(drive)


@pytest.fixture(scope="module")
def evaluated(rising: dict[str, Any]) -> dict[str, Any]:
    return streampaper.evaluate(rising)


def test_all_ten_roles_judge_every_eligible_instant(rising, evaluated) -> None:
    roles = evaluated["roles"]
    assert roles["present"] == sorted(streampaper.ROLES)
    eligible = [i for i in rising["instants"] if i["eligible"]]
    assert roles["evaluated_instants"] == len(eligible) == evaluated["decisions"]
    assert roles["ledger_entries"] == evaluated["decisions"]
    # the specialists' rules are the offline rules: VECTOR waits for 120 s
    assert evaluated["vector_setups"] > 0 and evaluated["pulse_triggers"] > 0
    assert roles["operational_verdicts"]["VECTOR"].get("INSUFFICIENT_MARKET_HISTORY", 0) > 0
    assert set(roles["commander_operational"]) == {"OBSERVE_MODE"}
    assert evaluated["executions_forwarded"] == 0
    assert evaluated["trade_release"] == "NOT_GRANTED"


def test_a_paper_entry_fills_five_seconds_later_at_the_proven_quote(rising, evaluated) -> None:
    paper = evaluated["paper"]
    assert paper["entries"] == 1  # one entry per curve, by the fixed terms
    (position,) = paper["positions"]
    decision = datetime.fromisoformat(position["decision_at"])
    assert datetime.fromisoformat(position["fill_at"]) == decision + timedelta(seconds=5)
    entered = [d for d in paper["decisions"] if d["commander_paper"] == "HYPOTHETICAL_ENTER"]
    assert [d["decision_at"] for d in entered] == [position["decision_at"]]
    assert entered[0]["pulse"] == "TRIGGERED" and entered[0]["trade_release"] == "NOT_GRANTED"
    fill = next(
        s for s in rising["snapshots"] if s["grid"] == "FILL" and s["at"] == position["fill_at"]
    )
    assert fill["eligible"] and str(position["tokens_minimum"]) == fill["quote"]["minimum_out"]
    # every later instant is refused by the one-entry-per-curve term only
    refused = {
        r
        for d in paper["decisions"]
        if d["decision_at"] > position["decision_at"]
        for r in d["failed"]
    }
    assert refused <= {"PAPER_LIMITS"}


def test_the_exit_is_evidenced_and_the_costs_are_explicit(evaluated) -> None:
    paper = evaluated["paper"]
    (position,) = paper["positions"]
    exit_ = position["exit"]
    assert exit_["evidenced"] and exit_["reason"] in streampaper.EXIT_RULES
    assert datetime.fromisoformat(exit_["fill_at"]) == datetime.fromisoformat(
        exit_["decision_at"]
    ) + timedelta(seconds=5)
    terms = streampaper.Terms.of(sp.PAPER_TERMS)
    cost = terms.entry + terms.network_fee + terms.rent
    assert exit_["pnl_after_all_costs_lamports"] == (
        exit_["sell_minimum_lamports"] - terms.network_fee - cost
    )
    assert (
        exit_["pnl_after_all_costs_lamports"]
        < exit_["pnl_after_curve_fees_lamports"]
        < exit_["pnl_before_costs_lamports"]
    )
    assert paper["pnl_after_all_costs_lamports"] == exit_["pnl_after_all_costs_lamports"]
    assert paper["claim"].startswith("NONE")
    ledger = paper["ledger"]
    assert [e["record"]["event"] for e in ledger["entries"]] == ["PAPER_ENTRY", "PAPER_EXIT"]
    assert all(e["record"]["label"].startswith("HYPOTHETICAL") for e in ledger["entries"])


def test_the_evaluation_is_deterministic(rising, evaluated) -> None:
    again = streampaper.evaluate(rising)
    assert again["decision_log_head"] == evaluated["decision_log_head"]
    assert again["paper"]["ledger"]["head"] == evaluated["paper"]["ledger"]["head"]


def test_no_decision_sees_what_came_after_it(rising, evaluated) -> None:
    """The same feed cut right after the entry decision: every decision up to
    it is the same, so none of them read a later observation."""
    drive = Drive(Curve("eval-rising"))
    _rising(drive)
    entry = datetime.fromisoformat(evaluated["paper"]["positions"][0]["decision_at"])
    cut = Drive(Curve("eval-rising"))
    seconds = 2.0
    for i in range(110):
        buy = i % 6 != 5
        trade = cut.curve.trade(
            at(seconds - 0.4),
            trader=f"r{i % 7}",
            buy=buy,
            amount=200_000_000 + 7_000_000 * i if buy else 2_000_000_000_000,
        )
        if at(seconds) > entry:
            break
        cut.logs(trade, seconds)
        cut.policy(seconds + 0.1)
        seconds += 5
    short = streampaper.evaluate(_document(cut, finish=(entry - at(0)).total_seconds() + 0.5))
    full = {d["decision_at"]: d for d in evaluated["paper"]["decisions"]}
    for decision in short["paper"]["decisions"]:
        same = full[decision["decision_at"]]
        assert {k: decision[k] for k in ("pulse", "vector", "commander_operational")} == {
            k: same[k] for k in ("pulse", "vector", "commander_operational")
        }
    # cut before its fill state exists, the entry cannot happen
    assert short["paper"]["entries"] == 0
    last = short["paper"]["decisions"][-1]
    assert last["decision_at"] == entry.isoformat()
    assert "FILL_STATE_PROVEN_AND_QUOTED" in last["failed"]


def test_a_position_without_a_proven_exit_state_is_not_evidenced(rising, evaluated) -> None:
    entry = evaluated["paper"]["positions"][0]
    document = json.loads(json.dumps(rising))
    document["snapshots"] = [
        s for s in document["snapshots"] if s["grid"] == "DECISION" or s["at"] <= entry["fill_at"]
    ]
    paper = streampaper.evaluate(document)["paper"]
    (position,) = paper["positions"]
    assert position["exit"]["evidenced"] is False
    assert paper["exits_unevidenced"] == 1 and paper["pnl_after_all_costs_lamports"] == 0


def test_a_mayhem_curve_is_never_filled(rising) -> None:
    document = json.loads(json.dumps(rising))
    document["follows"][0]["mayhem"] = True
    paper = streampaper.evaluate(document)["paper"]
    assert paper["entries"] == 0
    assert any("STANDARD_CURVE" in d["failed"] for d in paper["decisions"])


def test_a_flat_curve_gives_no_entry() -> None:
    drive = Drive(Curve("eval-flat"))
    _flat(drive)
    evaluation = streampaper.evaluate(_document(drive))
    paper = evaluation["paper"]
    assert paper["entries"] == 0 and paper["positions"] == []
    assert "PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP" in paper["entry_refusals"]


def test_a_changed_plan_or_term_is_refused(rising) -> None:
    document = json.loads(json.dumps(rising))
    document["plan"]["paper"]["entry_lamports"] = 900_000_000
    with pytest.raises(streampaper.EvaluationRefused, match="PLAN_DIGEST_MISMATCH"):
        streampaper.evaluate(document)
    with pytest.raises(streampaper.EvaluationRefused, match="PAPER_TERMS_UNKNOWN"):
        streampaper.Terms.of({**sp.PAPER_TERMS, "leverage": 2})


def test_the_offline_quote_restates_the_stream_quote() -> None:
    rng = random.Random(7)
    for _ in range(300):
        vs = rng.randrange(30_000_000_000, 110_000_000_000)
        vt = rng.randrange(300_000_000_000_000, 1_073_000_000_000_000)
        basis = {
            "virtual": [vs, vt],
            "real": [vs - 30_000_000_000 + 1, vt - 279_900_000_000_000],
            "fee_bps": rng.choice([0, 30, 95]),
            "creator_fee_bps": rng.choice([0, 5, 30]),
        }
        kwargs = {
            "state": ts.Reserves(vs, vt),
            "real_sol": basis["real"][0],
            "real_token": basis["real"][1],
            "fee_bps": basis["fee_bps"],
            "creator_fee_bps": basis["creator_fee_bps"],
        }
        lamports = rng.randrange(10_000_000, 2_000_000_000)
        minimum, expected, _ = ts.curve_quote(side=ts.Side.BUY, amount=lamports, **kwargs)
        assert streampaper.buy_quote(basis, lamports, ts.QUOTE_HAIRCUT_BPS) == (minimum, expected)
        tokens = rng.randrange(1_000_000_000, 10_000_000_000_000)
        try:
            minimum, expected, _ = ts.curve_quote(side=ts.Side.SELL, amount=tokens, **kwargs)
        except ts.QuoteRefused:
            with pytest.raises(ValueError):
                streampaper.sell_quote(basis, tokens, ts.QUOTE_HAIRCUT_BPS)
            continue
        assert streampaper.sell_quote(basis, tokens, ts.QUOTE_HAIRCUT_BPS) == (minimum, expected)


def test_the_cli_writes_a_protected_output(rising, tmp_path: Path, capsys) -> None:
    result = tmp_path / "result.json"
    result.write_text(json.dumps(rising))
    out = tmp_path / "out"
    assert streampaper.main(["--result", str(result), "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    written = Path(printed["written"])
    assert written.exists() and written.stat().st_mode & 0o777 == 0o600
    assert printed["trade_release"] == "NOT_GRANTED"
    assert pf.RULES and printed["paper"]["entries"] == 1
