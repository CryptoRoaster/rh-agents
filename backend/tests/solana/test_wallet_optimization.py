"""Wallet intelligence optimisation: token accounts, versions, fair rounds,
the raw cache, Retry-After and the successor series. Offline.

Real public chain data only from the recorded version probe
(`fixtures/transaction_version_probe_01.json`); everything else is SYNTHETIC
(sha256 of a label) and served by an in-memory port. No provider is called.
"""

import copy
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update

from src.solana.programs import TOKEN_2022_PROGRAM
from src.solana.providerbudget.ledger import ApprovalState
from src.solana.wallets import enrichment as en
from src.solana.wallets import enrichseries as es
from src.solana.wallets import tradeviews as tv
from src.solana.wallets.address import associated_token_address
from src.solana.wallets.decoder import DecodeError, decode
from src.solana.wallets.helius import MAX_RETRY_AFTER_SECONDS, retry_after_seconds
from src.solana.wallets.pacing import ENRICHMENT_PACE
from src.solana.wallets.sql import (
    account_discovery,
    analysis_queue,
    enrichment_items,
    token_accounts,
    trade_tx,
    trades,
    tx_raw,
    wallet_signatures,
)
from tests.solana.test_provider_budget import Clock
from tests.solana.test_wallet_enrichment import (
    MINT,
    MINT_B,
    OTHER,
    SECOND,
    SHA,
    SOL,
    T0,
    WALLET,
    Chain,
    EnrichPort,
    Rig,
    ata,
    enrich_pass,
    ledger,
    node_tx,
    prepared,
    rig_for,
    rows,
    scenario,
    seed_default,
    seed_journal,
    sell_payload,
    window,
)
from tests.solana.test_wallet_intelligence import key
from tests.solana.test_wallet_trades import event, logs_line

PROBE = json.loads(
    (Path(__file__).parent / "fixtures" / "transaction_version_probe_01.json").read_text()
)
ALT = key("enrich-alt-account", on_curve=False)  # a token account that is not the ATA
ALT_B = key("enrich-alt-account-b", on_curve=False)


def probe(version: Any, trader_prefix: str) -> tuple[dict[str, Any], dict[str, Any]]:
    for item in PROBE["probes"]:
        answer, trade = item["answer"], item.get("logged_trade")
        if answer and trade and answer["version"] == version:
            if str(trade["trader"]).startswith(trader_prefix):
                return answer, trade
    raise AssertionError("probe not recorded")


def facts_of(answer: dict[str, Any], trade: dict[str, Any], *, max_version: int) -> en.TxFacts:
    facts, _ = en.trade_facts(
        answer,
        wallet=trade["trader"],
        mint=trade["mint"],
        finality="FINALIZED",
        received_at=T0,
        is_fixture=True,
        max_version=max_version,
    )
    return facts


# --- versions (recorded answers) -------------------------------------------------------


def test_the_recorded_version_1_answer_is_read_only_when_asked_for():
    answer, trade = probe(1, "CWQv8N")
    with pytest.raises(DecodeError, match="unsupported transaction version"):
        facts_of(answer, trade, max_version=0)
    facts = facts_of(answer, trade, max_version=1)
    assert (facts.classification, facts.version) == ("TRADE", "1")
    assert [t.side.value for t in facts.trades] == ["SELL"]
    (sold,) = facts.trades
    assert (str(sold.token_amount), str(sold.sol_amount)) == (
        trade["base_raw"],
        trade["quote_raw"],
    )
    assert facts.network_fee == answer["meta"]["fee"] and facts.wallet_paid_fee is True
    program = next(
        b["programId"] for b in answer["meta"]["postTokenBalances"] if b["mint"] == trade["mint"]
    )
    assert facts.owned_accounts == (
        associated_token_address(trade["trader"], trade["mint"], program),
    )


def test_a_version_1_answer_of_another_shape_and_higher_versions_stay_unsupported():
    answer, trade = probe(1, "CWQv8N")
    looked_up = copy.deepcopy(answer)
    looked_up["transaction"]["message"]["addressTableLookups"] = [
        {"accountKey": OTHER, "writableIndexes": [0], "readonlyIndexes": []}
    ]
    with pytest.raises(DecodeError, match="unverified shape"):
        facts_of(looked_up, trade, max_version=1)
    loaded = copy.deepcopy(answer)
    loaded["meta"]["loadedAddresses"] = {"writable": [OTHER], "readonly": []}
    with pytest.raises(DecodeError, match="unverified shape"):
        facts_of(loaded, trade, max_version=1)
    later = copy.deepcopy(answer)
    later["version"] = 2
    with pytest.raises(DecodeError, match="unsupported transaction version"):
        facts_of(later, trade, max_version=1)
    with pytest.raises(ValueError):
        decode(answer, finality="FINALIZED", received_at=T0, is_fixture=True, max_version=2)


def test_the_recorded_answers_name_a_token_account_that_is_not_the_associated_one():
    """haqq6qnV, one of the wallets whose associated accounts listed nothing,
    traded from another token account: the balances name it with its owner."""
    answer, trade = probe(0, "haqq6q")
    facts = facts_of(answer, trade, max_version=1)
    assert facts.classification == "TRADE" and len(facts.owned_accounts) == 1
    (owned,) = facts.owned_accounts
    derived = {
        associated_token_address(trade["trader"], trade["mint"], program)
        for program in (TOKEN_2022_PROGRAM, "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
    }
    assert owned not in derived


# --- token accounts the wallet used ------------------------------------------------------


def alt_scenario(*, owner: str | None = None) -> tuple[Chain, dict[str, str]]:
    """WALLET traded MINT from ALT (not its associated account, which lists
    nothing); the journal saw the sell only."""
    chain, _ = scenario()
    chain.histories[ata(WALLET, MINT)] = []
    line = json.loads(logs_line("enrich-sell", 300, [sell_payload()]))
    sigs = {
        "buy": chain.add(
            node_tx(
                "enrich-alt-buy",
                WALLET,
                MINT,
                slot=120,
                payloads=[event(WALLET, MINT, buy=True, sol=SOL // 2, tokens=1_500, fee=5_000)],
                pre=0,
                post=1_500,
                account=ALT,
                owner=owner,
            ),
            ALT,
        ),
        "sell": chain.add(
            node_tx(
                "enrich-sell",
                WALLET,
                MINT,
                slot=300,
                pre=1_500,
                post=0,
                logs=line["entry"]["raw"]["value"]["logs"],
                account=ALT,
                owner=owner,
            ),
            ALT,
        ),
    }
    return chain, sigs


async def test_the_account_a_wallet_traded_from_is_found_from_a_known_trade(
    wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, sigs = alt_scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.exhausted and report.stop_reason is None
    assert report.counts["discovery_found"] == 1
    # The known sell was read once (for the discovery), the buy once; the
    # account ALT is listed without any account read of its own.
    fetched = [call[1] for call in port.calls if call[0] == "transaction"]
    assert sorted(fetched) == sorted([sigs["sell"], sigs["buy"]])
    listed = [call[1] for call in port.calls if call[0] == "signatures"]
    assert listed == [ata(WALLET, MINT), ALT]
    assert set(port.asked_versions) == {en.MAX_TX_VERSION}
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.account_confirmed, item.note, item.token_account) == (
        "DONE",
        True,
        None,
        ALT,
    )
    accounts = {r.account: r for r in await rows(wallet_sessions, token_accounts)}
    assert accounts[ata(WALLET, MINT)].state == "EMPTY"
    assert accounts[ata(WALLET, MINT)].known_covered == 0
    # Both trades are known once the buy is added; ALT lists both.
    assert (accounts[ALT].source, accounts[ALT].state, accounts[ALT].known_covered) == (
        en.ACCOUNT_FROM_TX,
        "READ",
        2,
    )
    assert accounts[ALT].evidence_signature == sigs["sell"]
    (found,) = await rows(wallet_sessions, account_discovery)
    assert (found.outcome, found.account, found.signature) == ("FOUND", ALT, sigs["sell"])
    assert sorted(r.side for r in await rows(wallet_sessions, trades)) == ["BUY", "SELL"]
    # The sell's facts (fee, payer) are kept from the discovery read.
    tx = {r.signature: r for r in await rows(wallet_sessions, trade_tx)}
    assert tx[sigs["sell"]].classification == "TRADE"
    assert len(await rows(wallet_sessions, tx_raw)) == 2
    async with wallet_sessions() as session:
        _, complete = await en.wallet_enrichment(session, WALLET)
    assert complete == frozenset({MINT})


async def test_an_account_whose_owner_the_balances_do_not_name_is_never_adopted(
    wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = alt_scenario(owner=OTHER)  # the balances name another owner
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.account_confirmed, item.note) == (
        "DONE",
        False,
        "TOKEN_ACCOUNT_NOT_CONFIRMED",
    )
    (found,) = await rows(wallet_sessions, account_discovery)
    assert (found.outcome, found.account) == ("NOT_ATTRIBUTABLE", None)
    assert ALT not in {r.account for r in await rows(wallet_sessions, token_accounts)}
    assert ALT not in {call[1] for call in port.calls if call[0] == "signatures"}


async def test_the_next_mint_skips_the_associated_account_the_wallet_does_not_use(
    wallet_sessions, ledger_db
):
    sell_b = event(WALLET, MINT_B, buy=False, sol=SOL // 10, tokens=700, fee=1_000)
    await seed_journal(
        wallet_sessions,
        logs_line("enrich-sell", 300, [sell_payload()]),
        logs_line("enrich-sell-b", 310, [sell_b]),
    )
    batch = await prepared(wallet_sessions)
    chain, _ = alt_scenario()
    chain.accounts[MINT_B] = chain.accounts[MINT]
    chain.histories[ata(WALLET, MINT_B)] = []
    line_b = json.loads(logs_line("enrich-sell-b", 310, [sell_b]))
    chain.add(
        node_tx(
            "enrich-sell-b",
            WALLET,
            MINT_B,
            slot=310,
            pre=700,
            post=0,
            logs=line_b["entry"]["raw"]["value"]["logs"],
            account=ALT_B,
        ),
        ALT_B,
    )
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1", credits=1_000)
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.exhausted
    assert report.counts["ata_listings_skipped"] == 1
    listed = [call[1] for call in port.calls if call[0] == "signatures"]
    derived = {ata(WALLET, MINT), ata(WALLET, MINT_B)}
    assert len([a for a in listed if a in derived]) == 1  # one empty ATA is enough
    states = {r.account: r.state for r in await rows(wallet_sessions, token_accounts)}
    assert sorted(states[a] for a in derived) == ["EMPTY", "NOT_READ_WALLET_PATTERN"]
    items = await rows(wallet_sessions, enrichment_items)
    assert {(i.mint, i.state, i.note) for i in items} == {
        (MINT, "DONE", None),
        (MINT_B, "DONE", None),
    }


async def test_items_settled_by_the_first_rules_are_reopened_once(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = alt_scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    # The first rules: no discovery, no account record.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(en, "MAX_DISCOVERIES_PER_ITEM", 0)
        await enrich_pass(
            wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
        ).run_items()
    async with wallet_sessions.begin() as session:
        await session.execute(delete(token_accounts))
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.note) == ("DONE", "TOKEN_ACCOUNT_NOT_CONFIRMED")
    await window(budget, "ENRICH_W2")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W2").run_items()
    assert report.counts["items_reopened"] == 1 and report.counts["discovery_found"] == 1
    assert ata(WALLET, MINT) not in {c[1] for c in port.calls if c[0] == "signatures"}
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.account_confirmed, item.note) == ("DONE", True, None)
    (queued,) = await rows(wallet_sessions, analysis_queue)
    assert queued.state == "DONE"
    await window(budget, "ENRICH_W3")
    again = EnrichPort(chain)
    third = await enrich_pass(wallet_sessions, budget, again, clock, batch, "ENRICH_W3").run_items()
    assert third.counts["items_reopened"] == 0 and again.calls == []


async def test_a_version_0_refusal_of_the_first_rules_is_read_again_at_version_1(
    wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, sigs = scenario()
    answer, _ = probe(1, "CWQv8N")
    buy = chain.transactions[sigs["buy"]]
    buy["version"] = 1  # the probed version 1 shape: no lookups, nothing loaded
    buy["transaction"]["message"]["header"] = dict(answer["transaction"]["message"]["header"])
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    # Back to what the first rules left: the buy refused at version 0, its
    # facts and trade absent, the item settled without an account record.
    async with wallet_sessions.begin() as session:
        await session.execute(delete(token_accounts))
        await session.execute(delete(trade_tx).where(trade_tx.c.signature == sigs["buy"]))
        await session.execute(delete(trades).where(trades.c.signature == sigs["buy"]))
        await session.execute(delete(tx_raw))
        await session.execute(
            update(wallet_signatures)
            .where(wallet_signatures.c.signature == sigs["buy"])
            .values(decode_error=en.VERSION_REFUSED_V0)
        )
    await window(budget, "ENRICH_W2")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W2").run_items()
    assert report.counts["items_reopened"] == 1
    assert report.counts["version_1_read_again"] == 1
    assert [c[1] for c in port.calls if c[0] == "transaction"] == [sigs["buy"]]
    assert port.asked_versions == [1]
    stored = {r.signature: r for r in await rows(wallet_sessions, trade_tx)}
    assert stored[sigs["buy"]].detail["version"] == "1"
    (signature_row,) = await rows(
        wallet_sessions, wallet_signatures, wallet_signatures.c.signature == sigs["buy"]
    )
    assert signature_row.decode_error is None
    assert "BUY" in {r.side for r in await rows(wallet_sessions, trades)}


async def test_the_raw_cache_answers_a_transaction_read_before(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = alt_scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    # Everything set back except the raw answers: nothing is asked again.
    async with wallet_sessions.begin() as session:
        await session.execute(delete(trade_tx))
        await session.execute(delete(trades).where(trades.c.side == "BUY"))
        await session.execute(delete(account_discovery))
        await session.execute(
            update(wallet_signatures).values(processed_at=None, decode_error=None)
        )
        await session.execute(
            update(enrichment_items).values(state="LISTED", note=None, account_confirmed=None)
        )
    await window(budget, "ENRICH_W2")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W2").run_items()
    assert port.count("transaction") == 0
    assert report.counts["cache_hits"] >= 1


# --- fair rounds -------------------------------------------------------------------------


def test_a_round_gives_every_wallet_one_step_the_longest_waiting_first():
    def item(wallet: str, mint: str, minutes: int) -> Any:
        return SimpleNamespace(wallet=wallet, mint=mint, updated_at=T0 + timedelta(minutes=minutes))

    # As `_open_items` orders them: priority first, then least recently served.
    big = [item("big", f"m{i}", i) for i in range(50)]
    ordered = [*big, item("small", "s0", 5), item("third", "t0", -1)]
    chosen = en.EnrichmentPass.round_of(ordered)
    assert [(c.wallet, c.mint) for c in chosen] == [("third", "t0"), ("big", "m0"), ("small", "s0")]


# --- rate limits ---------------------------------------------------------------------------


def test_retry_after_is_read_as_whole_seconds_and_capped():
    assert retry_after_seconds("30") == 30
    assert retry_after_seconds(" 0 ") == 0
    assert retry_after_seconds("999999") == MAX_RETRY_AFTER_SECONDS
    for value in (None, "", "-1", "1.5", "Wed, 21 Oct 2026 07:28:00 GMT", "abc"):
        assert retry_after_seconds(value) is None
    assert (ENRICHMENT_PACE.per_second, ENRICHMENT_PACE.per_minute) == (2, 60)
    assert ENRICHMENT_PACE.min_interval == 0.5


@pytest.mark.parametrize(("retry", "expected"), [(2_400, 2_400.0), (99_999, 3_600.0), (60, 900.0)])
async def test_a_rate_limit_waits_at_least_what_the_provider_asked(
    tmp_path, wallet_sessions, ledger_db, retry, expected
):
    rig, _ = await rig_for(
        tmp_path,
        wallet_sessions,
        ledger_db,
        outcomes=[("PROVIDER_RATE_LIMITED", {"retry_after_seconds": retry}), "STOP_REQUESTED"],
    )
    assert await rig.controller().run() == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    (cool,) = [r for r in journal if r["event"] == "STATE" and r.get("state") == "COOLDOWN"]
    assert cool["cooldown"] == expected


async def test_cooldowns_of_the_day_survive_a_controller_restart(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(
        tmp_path,
        wallet_sessions,
        ledger_db,
        outcomes=["PROVIDER_RATE_LIMITED", "STOP_REQUESTED"],
    )
    assert await rig.controller().run() == 0
    rig.outcomes = ["PROVIDER_RATE_LIMITED", "STOP_REQUESTED"]
    assert await rig.controller().run() == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    cool = [
        r["cooldown"] for r in journal if r["event"] == "STATE" and r.get("state") == "COOLDOWN"
    ]
    assert cool == [900.0, 1_800.0]  # the restart did not reset the day's count


# --- the successor series -------------------------------------------------------------------


def test_the_first_series_keeps_its_terms_and_the_successor_has_its_own_ceilings():
    one = UUID(int=1)
    two = UUID(int=2)
    first = es.series_terms(
        SHA, batch_id=one, days=7, wallets=20, day_credits=1_000, total_credits=7_000
    )
    assert first["batch_id"] == str(one) and first["order"] == en.ORDER
    assert not {"batch_ids", "pass_rules", "pace"} & set(first)
    with pytest.raises(es.SeriesRefused, match="SERIES_SINGLE_BATCH"):
        es.series_terms(
            SHA, batch_ids=[one, two], days=7, wallets=20, day_credits=1_000, total_credits=7_000
        )
    second_id = "RH_WALLET_ENRICHMENT_SERIES_02"
    successor = es.series_terms(
        SHA,
        batch_ids=[one, two],
        days=7,
        wallets=100,
        day_credits=16_000,
        total_credits=112_000,
        series_id=second_id,
    )
    assert successor["batch_ids"] == [str(one), str(two)]
    assert successor["order"] == es.OPT_ORDER and successor["pass_rules"] == en.PASS_RULES
    assert successor["pace"] == {"per_second": 2, "per_minute": 60, "min_interval": 0.5}
    refusals = {
        "SERIES_DAYS_OUT_OF_RANGE": {"days": 8},
        "SERIES_WALLETS_OUT_OF_RANGE": {"wallets": 101},
        "SERIES_DAY_CREDITS_OUT_OF_RANGE": {"day_credits": 16_001},
        "SERIES_TOTAL_CREDITS_OUT_OF_RANGE": {"total_credits": 112_001},
    }
    for code, change in refusals.items():
        values: dict[str, Any] = {
            "days": 7,
            "wallets": 100,
            "day_credits": 16_000,
            "total_credits": 112_000,
            **change,
        }
        with pytest.raises(es.SeriesRefused, match=code):
            es.series_terms(SHA, batch_ids=[one], series_id=second_id, **values)
    with pytest.raises(es.SeriesRefused, match="SERIES_TOTAL_CREDITS_OUT_OF_RANGE"):
        es.series_terms(
            SHA,
            batch_ids=[one],
            series_id=second_id,
            days=2,
            wallets=40,
            day_credits=4_000,
            total_credits=8_001,  # above days × day credits
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_BATCHES_INVALID"):
        es.series_terms(
            SHA,
            batch_ids=[one, one],
            series_id=second_id,
            days=1,
            wallets=1,
            day_credits=100,
            total_credits=100,
        )


async def test_a_series_is_refused_while_another_is_in_force(tmp_path, wallet_sessions, ledger_db):
    rig, batch = await rig_for(tmp_path, wallet_sessions, ledger_db)
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_02") == [
        "RH_WALLET_ENRICHMENT_SERIES_01"
    ]
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_01") == []
    await rig.budget.finish(
        "RH_WALLET_ENRICHMENT_SERIES_01", actor="operator", state=ApprovalState.REVOKED
    )
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_02") == []


def test_a_controller_of_another_series_on_this_host_is_seen(tmp_path):
    first = tmp_path / "RH_WALLET_ENRICHMENT_SERIES_01"
    second = tmp_path / "RH_WALLET_ENRICHMENT_SERIES_02"
    assert es.other_controllers(second) == []
    with es.single_controller(first):
        assert es.other_controllers(second) == ["RH_WALLET_ENRICHMENT_SERIES_01"]
        assert es.other_controllers(first) == []
    assert es.other_controllers(second) == []


async def test_a_follow_up_batch_takes_only_wallets_of_no_earlier_batch(wallet_sessions):
    await seed_default(wallet_sessions)
    first = await prepared(wallet_sessions)
    with pytest.raises(en.EnrichmentRefused, match="ENRICHMENT_BATCH_OPEN"):
        await en.prepare_batch(wallet_sessions, now=T0, fixture=True)
    with pytest.raises(en.EnrichmentRefused, match="FOLLOW_UP_COUNT_OUT_OF_RANGE"):
        await en.prepare_batch(
            wallet_sessions, now=T0, fixture=True, follow_up=True, count=81, comparison=0
        )
    sell_second = event(SECOND, MINT_B, buy=False, sol=SOL // 10, tokens=700, fee=1_000)
    await seed_journal(wallet_sessions, logs_line("enrich-second-sell", 320, [sell_second]))
    preview = await en.preview_batch(wallet_sessions, fixture=True, follow_up=True)
    assert [w["address"] for w in preview["wallets"]] == [SECOND]
    assert preview["excluded_earlier_batches"] == 1
    result = await en.prepare_batch(
        wallet_sessions,
        now=T0 + timedelta(hours=1),
        fixture=True,
        follow_up=True,
        count=5,
        comparison=1,
    )
    assert [w["address"] for w in result["wallets"]] == [SECOND]
    assert UUID(result["batch_id"]) != first
    batches = await en.all_batch_progress(wallet_sessions)
    assert [b["batch_id"] for b in batches] == [str(first), result["batch_id"]]
    combined = en.combined_progress(batches)
    assert combined is not None and combined["items_total"] == 2


async def series_02(rig: Rig, batches: list[UUID]) -> None:
    await rig.budget.finish(
        "RH_WALLET_ENRICHMENT_SERIES_01", actor="operator", state=ApprovalState.REVOKED
    )
    await rig.budget.issue(
        es.series_spec(
            "RH_WALLET_ENRICHMENT_SERIES_02",
            code_sha=SHA,
            batch_ids=batches,
            starts_at=rig.clock(),
            days=7,
            issued_by="operator",
            wallets=40,
            day_credits=1_000,
            total_credits=7_000,
        )
    )


async def test_the_successor_works_its_batches_in_order_to_their_end(
    tmp_path, wallet_sessions, ledger_db
):
    rig, first = await rig_for(tmp_path, wallet_sessions, ledger_db)
    sell_second = event(SECOND, MINT_B, buy=False, sol=SOL // 10, tokens=700, fee=1_000)
    await seed_journal(wallet_sessions, logs_line("enrich-second-sell", 320, [sell_second]))
    follow = await en.prepare_batch(
        wallet_sessions,
        now=T0 + timedelta(hours=1),
        fixture=True,
        follow_up=True,
        count=5,
        comparison=1,
    )
    second = UUID(follow["batch_id"])
    rig.chain.accounts[MINT_B] = rig.chain.accounts[MINT]
    await series_02(rig, [first, second])
    code = await rig.controller("RH_WALLET_ENRICHMENT_SERIES_02").run()
    assert code == 0
    items = await rows(wallet_sessions, enrichment_items)
    assert {i.state for i in items} == {"DONE"} and len(items) == 2
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    stopped = [r for r in journal if r.get("state") == "STOPPED"]
    assert stopped and stopped[-1]["reason"] == "BATCH_COMPLETE"


async def test_trader_table_pages_filters_and_sorts_every_trader(wallet_sessions):
    await seed_default(wallet_sessions)
    sell_second = event(SECOND, MINT_B, buy=False, sol=SOL // 10, tokens=700, fee=1_000)
    buy_second = event(SECOND, MINT_B, buy=True, sol=SOL // 20, tokens=700, fee=1_000)
    await seed_journal(
        wallet_sessions,
        logs_line("enrich-second-buy", 310, [buy_second]),
        logs_line("enrich-second-sell", 320, [sell_second]),
    )
    first = await tv.trader_wallets(wallet_sessions, limit=1)
    assert first["total"] == 2 and len(first["rows"]) == 1
    assert first["rows"][0]["address"] == SECOND  # two trades
    page = await tv.trader_wallets(wallet_sessions, limit=1, offset=1)
    assert [r["address"] for r in page["rows"]] == [WALLET]
    found = await tv.trader_wallets(wallet_sessions, query=WALLET[:6])
    assert [r["address"] for r in found["rows"]] == [WALLET]
    gaps = await tv.trader_wallets(wallet_sessions, quality="SELLS_WITHOUT_BUY")
    assert [r["address"] for r in gaps["rows"]] == [WALLET]
    closed = await tv.trader_wallets(wallet_sessions, sort="closed")
    assert closed["rows"][0]["address"] == SECOND
    assert closed["rows"][0]["trades_without_known_network_cost"] >= 0
    ascending = await tv.trader_wallets(wallet_sessions, sort="hit_rate", descending=False)
    assert ascending["total"] == 2  # unknown hit rates listed last, never dropped
    with pytest.raises(ValueError):
        await tv.trader_wallets(wallet_sessions, sort="profit")
    async with wallet_sessions() as session:
        assert (await session.execute(select(trades.c.wallet).distinct())).all()


async def test_the_measurement_counts_by_pass_rules_and_compares_on_the_same_data(
    wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = alt_scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    # Fixture passes are never counted as live figures.
    measured = await tv.measurement(wallet_sessions)
    assert measured["by_pass_rules"] == {}
    assert measured["comparison"]["wallets_compared"] == 1
    assert measured["comparison"]["sells_without_buy_resolved"] == 1
    assert measured["comparison"]["wallets_with_improved_cost_basis"] == 1
    assert measured["accounts"]["discoveries"] == {"FOUND": 1}
