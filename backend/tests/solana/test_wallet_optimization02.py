"""RH-WALLET-INTELLIGENCE-OPTIMIZATION-02: PumpSwap trades from real mainnet
answers, the stored-answer reprocessing, the per-item cost bounds, the token
program reuse, the method-aware window request cap, the intake plan, the
billing-period renewal policy, the window figures from the ledger (and the
idempotent correction of the day figures), the throughput replay and the
launchd supervisor's crash-loop hold."""

import hashlib
import json
import plistlib
import subprocess
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from src.solana.address import b58decode, b58encode
from src.solana.providerbudget import renewal as rn
from src.solana.providerbudget.ledger import (
    ApprovalState,
    BillingPeriodSpec,
    BudgetRefused,
    SharedBudget,
    init_ledger,
)
from src.solana.wallets import enrichment as en
from src.solana.wallets import enrichseries as es
from src.solana.wallets import pumpamm
from src.solana.wallets import register as rg
from src.solana.wallets import throughput as tp
from src.solana.wallets import windowfigures as wf
from src.solana.wallets.sql import (
    enrichment_items,
    operation_days,
    operation_windows,
    trade_tx,
    trades,
    tx_raw,
)
from src.solana.wallets.store import ensure_source, insert_ignore
from tests.solana.test_provider_budget import PERIOD, Clock
from tests.solana.test_wallet_enrichment import (
    JOURNAL,
    PLAN,
    T0,
    rig_for,
    rows,
)

HERE = Path(__file__).resolve().parent
FIXTURE = json.loads((HERE / "fixtures" / "pump_amm_mainnet.json").read_text())
IDL = json.loads((HERE / "idl" / "pump_amm_excerpt.json").read_text())
SUPERVISOR = HERE.parents[2] / "ops" / "wallet-enrichment" / "supervise.sh"


def _anchor(name: str, prefix: str) -> bytes:
    return hashlib.sha256(f"{prefix}:{name}".encode()).digest()[:8]


# --- PumpSwap: the program's own layout, verified ------------------------------------


def test_the_event_and_instruction_discriminators_are_the_idl_s_and_anchor_s():
    events = {name: bytes(e["discriminator"]) for name, e in IDL["events"].items()}
    assert events["BuyEvent"] == pumpamm.BUY_EVENT == _anchor("BuyEvent", "event")
    assert events["SellEvent"] == pumpamm.SELL_EVENT == _anchor("SellEvent", "event")
    assert events["DepositEvent"] == pumpamm.DEPOSIT_EVENT
    assert events["WithdrawEvent"] == pumpamm.WITHDRAW_EVENT
    assert events["CreatePoolEvent"] == pumpamm.CREATE_POOL_EVENT
    for disc, (name, _side) in pumpamm.TRADE_INSTRUCTIONS.items():
        assert disc == _anchor(name, "global"), name
    assert pumpamm.MULTI_HOP_SWAP == _anchor("multi_hop_swap", "global")
    assert IDL["source"]["commit"] == pumpamm.IDL_COMMIT


@pytest.mark.parametrize("item", FIXTURE["transactions"], ids=lambda i: i["signature"][:8])
def test_real_pumpswap_trades_are_read_with_their_wallet_side_and_amounts(item):
    facts, _ = en.trade_facts(
        item["raw"],
        wallet=item["wallet"],
        mint=item["mint"],
        finality="finalized",
        received_at=T0,
        is_fixture=True,
        max_version=en.MAX_TX_VERSION,
    )
    assert facts.classification == "TRADE"
    (trade,) = facts.amm_trades
    delta = int(item["token_delta"])
    assert trade.wallet == item["wallet"] and trade.mint == item["mint"]
    assert trade.side == ("BUY" if delta > 0 else "SELL")
    assert (trade.token_amount if trade.side == "BUY" else -trade.token_amount) == delta
    assert trade.quote_amount > 0 and trade.fee >= 0 and trade.creator_fee >= 0
    assert trade.index >= pumpamm.AMM_INDEX_BASE
    assert facts.detail["venue"] == pumpamm.VENUE
    # The same answer read for another wallet holds no trade of it.
    other, _ = en.trade_facts(
        item["raw"],
        wallet=pumpamm.PUMP_AMM_PROGRAM,
        mint=item["mint"],
        finality="finalized",
        received_at=T0,
        is_fixture=True,
        max_version=en.MAX_TX_VERSION,
    )
    assert other.amm_trades == ()


def test_a_buy_s_cost_and_a_sell_s_proceeds_are_the_wallet_s_sol_change():
    """Outer (signed by the wallet) transactions: what the wallet paid or got
    is its SOL balance change less the network fee (and nothing else moved)."""
    checked = 0
    for item in FIXTURE["transactions"]:
        raw = item["raw"]
        keys = [
            k if isinstance(k, str) else k["pubkey"]
            for k in raw["transaction"]["message"]["accountKeys"]
        ]
        envelope = en.tx.from_get_transaction(raw, received_at=T0, is_fixture=True)
        outer = any(
            not ins.inner
            and ins.program_id == pumpamm.PUMP_AMM_PROGRAM
            and bytes(ins.data[:8]) in pumpamm.TRADE_INSTRUCTIONS
            for ins in envelope.instructions or ()
        )
        if keys[0] != item["wallet"] or not outer:
            continue  # inside another program: other SOL moves (wraps, rent) join in
        (trade,) = pumpamm.read_amm(envelope).of(item["wallet"], item["mint"])
        meta = raw["meta"]
        sol = meta["postBalances"][0] - meta["preBalances"][0] + meta["fee"]
        assert trade.cost_or_proceeds == (-sol if trade.side == "BUY" else sol)
        checked += 1
    assert checked == 2


def test_a_cut_event_is_a_named_problem_never_a_trade():
    item = FIXTURE["transactions"][0]
    raw = json.loads(json.dumps(item["raw"]))
    cut = 0
    for group in raw["meta"]["innerInstructions"]:
        for inner in group["instructions"]:
            data = b58decode(inner["data"], max_text=4_096) if inner.get("data") else b""
            if data[8:16] in (pumpamm.BUY_EVENT, pumpamm.SELL_EVENT):
                inner["data"] = b58encode(data[:60])
                cut += 1
    assert cut == 1
    reading = pumpamm.read_amm(en.tx.from_get_transaction(raw, received_at=T0, is_fixture=True))
    assert reading.trades == () and pumpamm.SHORT in reading.problems


# --- reprocessing stored answers -----------------------------------------------------


async def _unsupported(wallet_sessions: Any) -> None:
    async with wallet_sessions.begin() as session:
        await ensure_source(session, JOURNAL, T0)
        for item in FIXTURE["transactions"]:
            raw = item["raw"]
            sha = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
            await insert_ignore(
                session,
                tx_raw,
                {
                    "chain": "solana",
                    "signature": item["signature"],
                    "finality": "finalized",
                    "max_version": 0,
                    "version": str(raw.get("version", "legacy")),
                    "slot": int(raw["slot"]),
                    "raw": raw,
                    "raw_sha256": sha,
                    "source_key": JOURNAL.source_key,
                    "fetched_at": T0,
                    "is_fixture": True,
                },
                ["chain", "signature"],
            )
            await insert_ignore(
                session,
                trade_tx,
                {
                    "chain": "solana",
                    "signature": item["signature"],
                    "wallet": item["wallet"],
                    "mint": item["mint"],
                    "slot": int(raw["slot"]),
                    "block_time": T0,
                    "success": True,
                    "fee_payer": item["wallet"],
                    "network_fee": Decimal(raw["meta"]["fee"]),
                    "wallet_paid_fee": True,
                    "tips": Decimal(0),
                    "tip_accounts": [],
                    "classification": "UNSUPPORTED",
                    "token_delta": Decimal(item["token_delta"]),
                    "curve_trades": 0,
                    "detail": {
                        "reason": "TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM",
                        "programs": [pumpamm.PUMP_AMM_PROGRAM],
                        "venue": pumpamm.VENUE,
                    },
                    "raw_sha256": sha,
                    "source_key": JOURNAL.source_key,
                    "fetched_at": T0,
                    "is_fixture": True,
                },
                ["chain", "signature", "wallet", "mint"],
            )


async def test_reprocessing_reads_stored_pumpswap_answers_once_and_only_counts_in_a_dry_run(
    wallet_sessions,
):
    await _unsupported(wallet_sessions)
    dry = await en.reprocess_stored(wallet_sessions, apply=False, fixture=True, now=T0)
    assert dry["unsupported"] == 4 and dry["trades_added"] == 4
    assert await rows(wallet_sessions, trades) == []  # nothing written
    first = await en.reprocess_stored(wallet_sessions, apply=True, fixture=True, now=T0)
    assert first["trades_added"] == 4 and first["reclassified"]["TRADE"] == 4
    stored = await rows(wallet_sessions, trades)
    assert len(stored) == 4 and {r.curve_kind for r in stored} == {pumpamm.VENUE}
    assert {r.decoder for r in stored} == {pumpamm.DECODER}
    classes = {r.classification for r in await rows(wallet_sessions, trade_tx)}
    assert classes == {"TRADE"}
    again = await en.reprocess_stored(wallet_sessions, apply=True, fixture=True, now=T0)
    assert again["unsupported"] == 0 and again["trades_added"] == 0
    assert len(await rows(wallet_sessions, trades)) == 4


# --- bounds, reuse, caps, plan -------------------------------------------------------


def test_the_window_request_cap_follows_the_cheapest_method_and_the_pace():
    assert es.window_request_limit(0) == 0
    assert es.window_request_limit(50) == 50
    assert es.window_request_limit(1_330) == 1_330
    pace = es.ENRICHMENT_PACE_TERMS
    paced = min(
        es.WINDOW_SECONDS * pace["per_second"], es.WINDOW_SECONDS // 60 * pace["per_minute"]
    )
    assert es.window_request_limit(8_000) == paced == 1_800  # the pace bounds it
    assert es.window_request_limit(8_000) < 8_000


def test_the_intake_trickles_while_the_backlog_is_long_and_follows_otherwise():
    long = {"items_per_day": 30.0, "open_items": 1_000, "days_to_clear": 33.3}
    plan = rg.intake_plan(200, long)
    assert plan["mode"] == "TRICKLE" and plan["day_wallets"] == rg.INTAKE_TRICKLE_DAY_WALLETS
    short = {"items_per_day": 100.0, "open_items": 50, "days_to_clear": 0.5}
    plan = rg.intake_plan(200, short)
    assert plan["mode"] == "FOLLOW" and plan["day_wallets"] == 200
    idle = {"items_per_day": 0.0, "open_items": 0, "days_to_clear": None}
    assert rg.intake_plan(200, idle)["day_wallets"] <= 200


async def test_an_item_past_its_listing_bound_is_deferred_with_its_reason(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    monkeypatch.setattr(en, "MAX_LISTED_PER_ITEM", 2)
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db)
    assert await rig.controller().run() == 0
    items = await rows(wallet_sessions, enrichment_items)
    deferred = [i for i in items if i.state == en.DEFERRED]
    assert deferred and {i.note for i in deferred} == {en.HISTORY_LARGE}
    # Nothing is dropped: the item stays, with what was listed of it.
    assert all(i.listed > 2 for i in deferred)


async def test_a_mint_s_known_token_program_is_reused_not_read_again(wallet_sessions):
    from src.solana.programs import SPL_TOKEN_PROGRAM
    from tests.solana.test_wallet_enrichment import MINT, WALLET, prepared, seed_default

    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    async with wallet_sessions.begin() as session:
        await session.execute(
            update(enrichment_items)
            .where(enrichment_items.c.batch_id == batch, enrichment_items.c.mint == MINT)
            .values(token_program=SPL_TOKEN_PROGRAM)
        )
    async with wallet_sessions() as session:
        known = await en.known_token_programs(session, [MINT, WALLET], fixture=True)
    assert known == {MINT: SPL_TOKEN_PROGRAM}


# --- billing periods -----------------------------------------------------------------


def _terms(anchor: datetime = datetime(2026, 12, 6, tzinfo=UTC)) -> dict[str, Any]:
    return rn.renewal_terms(
        provider="HELIUS_FREE",
        anchor=anchor,
        reserved_limit=600_000,
        provider_plan_credits=1_000_000,
    )


def _period(begin: datetime, end: datetime) -> dict[str, Any]:
    return {"provider": "HELIUS_FREE", "period_id": "x", "starts_at": begin, "ends_at": end}


def test_the_next_period_is_due_only_within_the_lead_days_and_never_overlaps():
    terms = _terms()
    running = [_period(datetime(2026, 12, 6, tzinfo=UTC), datetime(2027, 1, 6, tzinfo=UTC))]
    assert rn.next_period(terms, running, datetime(2027, 1, 1, tzinfo=UTC)) is None
    spec = rn.next_period(terms, running, datetime(2027, 1, 4, tzinfo=UTC))
    assert spec is not None and spec.period_id == "2027-01-06/2027-02-06"
    assert spec.reserved_limit == 600_000 and spec.provider_plan_credits == 1_000_000
    ahead = [*running, _period(spec.starts_at, spec.ends_at)]
    assert rn.next_period(terms, ahead, datetime(2027, 1, 5, tzinfo=UTC)) is None
    # No period running (a gap): the aligned one containing now, never a back-fill.
    late = rn.next_period(terms, running, datetime(2027, 3, 10, tzinfo=UTC))
    assert late is not None and late.period_id == "2027-03-06/2027-04-06"
    # A running period off the anchor's grid: refused, not guessed.
    odd = [_period(datetime(2026, 12, 9, tzinfo=UTC), datetime(2027, 1, 9, tzinfo=UTC))]
    with pytest.raises(rn.RenewalRefused, match="RUNNING_PERIOD_NOT_ALIGNED"):
        rn.next_period(terms, odd, datetime(2027, 1, 8, tzinfo=UTC))
    assert rn.add_months(datetime(2027, 1, 31, tzinfo=UTC), 1).day == 28


def test_the_policy_refuses_a_cap_or_a_plan_the_safety_rule_does_not_hold_for():
    with pytest.raises(rn.RenewalRefused, match="SAFETY_BOUND_NOT_MET"):
        rn.renewal_terms(
            provider="HELIUS_FREE",
            anchor=datetime(2026, 12, 6, tzinfo=UTC),
            reserved_limit=500_000,
            provider_plan_credits=600_000,
        )
    with pytest.raises(rn.RenewalRefused, match="CAP_OUT_OF_RANGE"):
        rn.renewal_terms(
            provider="HELIUS_FREE",
            anchor=datetime(2026, 12, 6, tzinfo=UTC),
            reserved_limit=2_000_000,
            provider_plan_credits=1_000_000,
        )
    with pytest.raises(rn.RenewalRefused, match="LEAD_DAYS_OUT_OF_RANGE"):
        rn.renewal_terms(
            provider="HELIUS_FREE",
            anchor=datetime(2026, 12, 6, tzinfo=UTC),
            reserved_limit=600_000,
            provider_plan_credits=1_000_000,
            lead_days=9,
        )


async def test_the_renewal_registers_one_period_once_audited_and_stops_when_revoked(ledger_db):
    clock = Clock()
    sessions = await ledger_db()
    plan_period = BillingPeriodSpec(
        provider=PERIOD.provider,
        period_id="2026-12-06/2027-01-06",
        starts_at=PERIOD.starts_at,
        ends_at=PERIOD.ends_at,
        provider_plan_credits=1_000_000,
        reserved_limit=600_000,
        provenance={"test": True},
    )
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[plan_period], statements=[]
    )
    budget = SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )
    assert (await rn.renew(budget, now=clock()))["reason"] == "NO_POLICY"
    await budget.issue(
        rn.policy_spec(
            provider="HELIUS_FREE",
            anchor=datetime(2026, 12, 6, tzinfo=UTC),
            reserved_limit=600_000,
            provider_plan_credits=1_000_000,
            issued_by="test-operator",
            now=clock(),
        )
    )
    assert (await rn.renew(budget, now=clock()))["reason"] == "NOT_DUE"
    due = datetime(2027, 1, 4, 12, tzinfo=UTC)
    done = await rn.renew(budget, now=due)
    assert done["registered"] == "2027-01-06/2027-02-06"
    assert (await rn.renew(budget, now=due))["reason"] == "NOT_DUE"  # once
    periods = await rn.registered_periods(budget)
    assert [p["period_id"] for p in periods] == [
        "2026-12-06/2027-01-06",
        "2027-01-06/2027-02-06",
    ]
    assert periods[1]["reserved_limit"] == 600_000  # the cap unchanged
    events = await budget.approval_events_of(rn.POLICY_ID)
    assert [e["event"] for e in events].count(rn.EVENT) == 1
    status = rn.renewal_status(await rn.policy_record(budget), periods, due)
    assert status["policy"] == "IN_FORCE" and status["next_registered"] == "2027-01-06/2027-02-06"
    await budget.finish(rn.POLICY_ID, actor="test-operator", state=ApprovalState.REVOKED)
    later = datetime(2027, 2, 4, tzinfo=UTC)
    stopped = await rn.renew(budget, now=later)
    assert stopped["registered"] is None and stopped["reason"].startswith("POLICY_")
    with pytest.raises(BudgetRefused):
        await budget.record_event(rn.POLICY_ID, event=rn.EVENT, actor="x", detail="y")


# --- window figures from the ledger --------------------------------------------------


async def test_window_figures_are_the_ledger_s_and_the_day_correction_is_idempotent(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db)
    assert await rig.controller().run() == 0
    (window,) = await rows(wallet_sessions, operation_windows)
    usage = (await wf.ledger_windows(rig.budget, [window.window_id]))[window.window_id]
    methods = usage["by_method"]
    assert window.requests == sum(m["requests"] for m in methods.values()) > 0
    assert window.reserved == sum(m["reserved"] for m in methods.values())
    # Not credits / 10: the account lookups cost 1 credit, the history 10.
    if "getMultipleAccounts" in methods:
        assert window.requests > window.reserved // 10
    assert window.billed is None and window.billed_known == 0
    assert window.pass_revision == en.PASS_REVISION
    # A wrong historic day value (the old credits / 10) is corrected, once.
    await es.record_window(
        wallet_sessions,
        window.issued_at,
        reserved=window.reserved,
        requests=window.reserved // 10,
        summary={},
        stop_reason=None,
        fixture=True,
    )
    (day,) = await rows(wallet_sessions, operation_days, operation_days.c.kind == "ENRICHMENT")
    assert day.requests == window.reserved // 10 != window.requests
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    series_id = "RH_WALLET_ENRICHMENT_SERIES_01"
    dry = await wf.repair(
        rig.budget, wallet_sessions, series_id=series_id, journal=journal, apply=False, now=T0
    )
    assert dry["days"][0]["changed"] is True
    (unchanged,) = await rows(
        wallet_sessions, operation_days, operation_days.c.kind == "ENRICHMENT"
    )
    assert unchanged.requests == day.credits_reserved // 10  # a dry run writes nothing
    fixed = await wf.repair(
        rig.budget, wallet_sessions, series_id=series_id, journal=journal, apply=True, now=T0
    )
    assert fixed["days"][0]["after"]["requests"] == window.requests
    (after,) = await rows(wallet_sessions, operation_days, operation_days.c.kind == "ENRICHMENT")
    assert after.requests == window.requests and after.credits_reserved == window.reserved
    again = await wf.repair(
        rig.budget, wallet_sessions, series_id=series_id, journal=journal, apply=True, now=T0
    )
    assert again["window_rows_changed"] == 0 and not any(d["changed"] for d in again["days"])


# --- throughput replay ---------------------------------------------------------------


def _item(
    wallet: str, mint: str, *, listed: int, pages: int, fetched: int, trades: int
) -> dict[str, Any]:
    return {
        "batch_id": "b",
        "wallet": wallet,
        "mint": mint,
        "state": "DONE",
        "reason": "SELL_WITHOUT_BUY",
        "listed": listed,
        "failed_listed": 0,
        "pages_read": pages,
        "fetched": fetched,
        "trades_added": trades,
        "known": 0,
        "reached_start": True,
        "updated_at": T0,
    }


def test_the_replay_counts_bigger_pages_shared_mints_and_bounded_items_on_the_same_items():
    items = [
        _item("w1", "m1", listed=250, pages=3, fetched=10, trades=8),
        _item("w2", "m1", listed=40, pages=1, fetched=5, trades=4),
        _item("w3", "m2", listed=en.MAX_LISTED_PER_ITEM + 1, pages=11, fetched=0, trades=0),
    ]
    costs = tp.item_costs(items)
    assert costs["old"]["listing"] == (3 + 1 + 11) * tp.LISTING
    assert costs["new"]["listing"] == (1 + 1 + 1) * tp.LISTING
    assert costs["old"]["accounts"] == 3 and costs["new"]["accounts"] == 2  # two mints
    assert costs["deferred_by_bounds"][en.HISTORY_LARGE] == 1
    assert costs["new"]["total"] < costs["old"]["total"]
    rows_ = tp.scenarios(costs, items_per_wallet=1.0, open_items=30)
    budgets = {(r["rules"], r["day_credits"]) for r in rows_}
    assert ("CURRENT", 8_000) in budgets and ("V3", 16_000) in budgets
    assert all(r["needs_approval"] for r in rows_ if r["day_credits"] > 8_000)
    assert all(r["needs_approval"] for r in rows_ if r["rules"] == "V3_RESERVED_AS_BILLED")


# --- the launchd supervisor ----------------------------------------------------------


def _supervise(tmp_path: Path, *, exit_code: int, max_restarts: int = 2) -> tuple[int, Path]:
    root = tmp_path / "root"
    directory = root / "wallet-enrichment" / "OP"
    directory.mkdir(parents=True, exist_ok=True)
    runner = tmp_path / "run.sh"
    runner.write_text(f"#!/bin/bash\nexit {exit_code}\n")
    isready = tmp_path / "pg_isready"
    isready.write_text("#!/bin/bash\nexit 0\n")
    isready.chmod(0o755)
    done = subprocess.run(
        ["/bin/bash", str(SUPERVISOR), "OP", "/dev/null", str(tmp_path), "55438"],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "SOLANA_WALLET_ENRICHMENT_ROOT": str(root),
            "WALLET_RUN_SCRIPT": str(runner),
            "PG_ISREADY": str(isready),
            "PG_WAIT_TRIES": "1",
            "PG_WAIT_SECONDS": "0",
            "MAX_RESTARTS": str(max_restarts),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done.returncode, directory


def test_the_supervisor_holds_after_a_crash_loop_and_reports_itself(tmp_path):
    code, directory = _supervise(tmp_path, exit_code=137)
    assert code == 137
    status = json.loads((directory / "supervisor.json").read_text())
    assert status["kind"] == "LAUNCHD" and status["restarts"] == 1 and status["hold"] is None
    assert _supervise(tmp_path, exit_code=137)[0] == 137
    code, _ = _supervise(tmp_path, exit_code=137)  # the third start: held
    assert code == 0 and (directory / "HOLD").read_text().startswith("CRASH_LOOP")
    assert json.loads((directory / "supervisor.json").read_text())["hold"] == "CRASH_LOOP"
    # Held: nothing starts until the operator removes the file.
    marker = tmp_path / "started"
    (tmp_path / "run.sh").write_text(f"#!/bin/bash\ntouch {marker}\nexit 0\n")
    assert _supervise(tmp_path, exit_code=0)[0] == 0
    (directory / "HOLD").unlink()
    (directory / "supervisor.restarts").unlink()
    assert _supervise(tmp_path, exit_code=0)[0] == 0


def test_the_controller_reads_the_supervisor_file_into_its_detail(tmp_path):
    assert es.read_supervisor(tmp_path) == {"kind": "MANUAL"}
    (tmp_path / es.SUPERVISOR_FILE).write_text(json.dumps({"kind": "LAUNCHD", "restarts": 0}))
    assert es.read_supervisor(tmp_path)["kind"] == "LAUNCHD"
    (tmp_path / es.SUPERVISOR_FILE).write_text("{not json")
    assert es.read_supervisor(tmp_path)["kind"] in ("MANUAL", "UNREADABLE")


@pytest.mark.parametrize("label", ["pg-intelligence", "wallet-operation", "wallet-monitor"])
def test_an_agent_waits_for_a_checkout_that_is_mounted_after_login(tmp_path, label):
    """The reboot of 2026-12-28: launchd was faster than the volume of the checkout."""
    template = SUPERVISOR.parent / f"com.rh-agents.{label}.plist.template"
    argv = plistlib.loads(template.read_bytes())["ProgramArguments"]
    script = tmp_path / "volume" / "entry.sh"
    argv = [str(script) if a.startswith("__REPO__") else a for a in argv]
    argv[2] = argv[2].replace("sleep 5", "sleep 0.1")
    started = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    time.sleep(0.3)
    assert started.poll() is None  # waiting, not failed
    script.parent.mkdir()
    ready = tmp_path / "entry.sh"
    ready.write_text('echo "ran $*"\n')
    ready.rename(script)
    out, _ = started.communicate(timeout=30)
    assert started.returncode == 0 and out == f"ran {' '.join(argv[5:])}\n"
    argv[2] = argv[2].replace("seq 120", "seq 1")
    argv[4] = str(tmp_path / "never")
    gone = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    assert gone.returncode == 75 and "RUNTIME_NOT_MOUNTED" in gone.stdout  # launchd retries


def test_the_database_agent_has_a_locale():
    """postgres on macOS ends at once without one, and launchd passes none."""
    template = SUPERVISOR.parent / "com.rh-agents.pg-intelligence.plist.template"
    assert plistlib.loads(template.read_bytes())["EnvironmentVariables"]["LC_ALL"]


def test_the_launchd_renderer_leaves_no_placeholder(tmp_path):
    script = SUPERVISOR.parent / "launchd.sh"
    done = subprocess.run(
        ["/bin/bash", str(script), "render", "/repo", "OP", "/env", str(tmp_path / "out")],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LOG_DIR": str(tmp_path / "logs")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    for name in ("com.rh-agents.pg-intelligence.plist", "com.rh-agents.wallet-operation.plist"):
        text = (tmp_path / "out" / name).read_text()
        assert "__" not in text.replace("__REPO__", "") and "/repo/ops/wallet-enrichment/" in text
        # A working directory on a volume not mounted yet ends the agent with EX_CONFIG.
        assert "WorkingDirectory" not in plistlib.loads(text.encode())
    refused = subprocess.run(
        ["/bin/bash", str(script), "install", "/repo", "OP", "/env"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert refused.returncode == 2 and "REFUSED" in refused.stderr  # no confirmation
