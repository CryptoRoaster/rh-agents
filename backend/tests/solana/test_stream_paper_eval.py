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
from src.offline.contract import content_digest
from src.solana.live import pilotfeed as pf
from src.solana.live import stream_pilot as sp
from src.solana.live import tradestream as ts
from tests.solana.pilot_support import Curve, PostDrive, at

Drive = PostDrive  # v2: every evaluated curve went through the post-launch path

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
    """v2: a curve without net inflow is never chosen, so never followed."""
    drive = Drive(Curve("eval-flat"))
    _flat(drive)
    document = _document(drive)
    evaluation = streampaper.evaluate(document)
    paper = evaluation["paper"]
    assert paper["entries"] == 0 and paper["positions"] == []
    assert document["follows"] == [] and evaluation["decisions"] == 0
    refusals = [s.get("refusals", {}) for s in document["selection"]["screens"]]
    assert all(r for r in refusals) and all(
        set(r) <= {"NO_NET_INFLOW", "NET_INFLOW_BELOW_MIN", "LIQUIDITY_BELOW_MIN"} for r in refusals
    )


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


# -- v2: the security must be established, not merely "not blocked" --------------------


def _without(document: dict[str, Any], kind: str) -> dict[str, Any]:
    changed = json.loads(json.dumps(document))
    for launch in changed["bundle"]["launches"]:
        launch["observations"] = [o for o in launch["observations"] if o["kind"] != kind]
    changed["bundle"]["content_sha256"] = content_digest(changed["bundle"])
    return changed


def test_without_the_holder_read_no_entry_is_made(rising, evaluated) -> None:
    """v1's ATLAS_NOT_BLOCKED_NO_HARD_RISK let ATLAS INSUFFICIENT_DATA through."""
    assert evaluated["paper"]["entries"] == 1
    evaluation = streampaper.evaluate(_without(rising, "HOLDER_READ"))
    assert all(h["entries"] == 0 for h in evaluation["hypotheses"].values())
    assert evaluation["paper"]["entry_refusals"].get("SECURITY_VERIFIED", 0) > 0
    security = evaluation["security"]
    assert security["instants"].get("verified", 0) == 0
    assert security["instants"]["failed:SECURITY_VERIFIED"] == security["instants"]["evaluated"]


def test_without_the_mint_read_no_entry_is_made(rising) -> None:
    evaluation = streampaper.evaluate(_without(rising, "MINT_READ"))
    assert all(h["entries"] == 0 for h in evaluation["hypotheses"].values())


def test_the_hypotheses_share_security_fills_and_costs(evaluated) -> None:
    hypotheses = evaluated["hypotheses"]
    assert set(hypotheses) == set(streampaper.HYPOTHESES)
    assert hypotheses["AGENTS"]["entries"] == evaluated["paper"]["entries"]
    terms = streampaper.Terms.of(sp.PAPER_TERMS)
    for name, book in hypotheses.items():
        assert book["entries"] <= 1, name  # one entry per curve, one curve
        costs = book["costs_lamports"]
        if book["exits_evidenced"]:
            assert costs["haircut_network_and_rent"] >= 2 * terms.network_fee + terms.rent
            assert book["pnl_after_all_costs_lamports"] == (
                book["pnl_before_costs_lamports"]
                - costs["curve_fees_and_impact"]
                - costs["haircut_network_and_rent"]
            )
            assert book["mean_hold_seconds"] is not None
            assert book["wins_after_all_costs"] + book["losses_after_all_costs"] == book["entries"]
    # the naive baseline enters at the first secure instant: never after the agents
    first = hypotheses["FIRST_SECURE_INSTANT"]
    assert first["entries"] == 1
    assert evaluated["hypotheses_claim"].startswith("a comparison")


def test_a_fill_below_the_liquidity_floor_is_refused(rising) -> None:
    """The floor is a term of the plan (bound by its digest): raised beyond the
    curve's real SOL, no rule may enter."""
    document = json.loads(json.dumps(rising))
    document["plan"]["paper"]["security_required"]["min_real_sol_lamports"] = 10**15
    body = {k: v for k, v in document["plan"].items() if k != "digest"}
    document["plan"]["digest"] = document["plan_digest"] = sp._digest(body)
    evaluation = streampaper.evaluate(document)
    assert all(h["entries"] == 0 for h in evaluation["hypotheses"].values())
    assert evaluation["paper"]["entry_refusals"].get("LIQUIDITY_SUFFICIENT", 0) > 0
