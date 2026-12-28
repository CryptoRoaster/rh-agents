"""Trade history enrichment and its continuous controller. Offline.

Every address, signature and transaction here is SYNTHETIC (sha256 of a label)
and served by an in-memory port (or the simulated Helius transport); no
provider is called. Provider faults are simulated only.
"""

import base64
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select, update

from src.solana.address import b58encode
from src.solana.live.fixture import signature
from src.solana.programs import PUMP_FUN_PROGRAM, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from src.solana.providerbudget.ledger import (
    ApprovalState,
    BudgetRefused,
    LedgerPlan,
    SharedBudget,
    init_ledger,
)
from src.solana.wallets import enrichment as en
from src.solana.wallets import enrichseries as es
from src.solana.wallets import performance as perf
from src.solana.wallets import trades as tr
from src.solana.wallets.address import associated_token_address
from src.solana.wallets.analysis import BudgetedPort, ProviderHalt, UnsupportedTransactionVersion
from src.solana.wallets.decoder import SYSTEM_PROGRAM
from src.solana.wallets.sql import (
    analysis_queue,
    analysis_runs,
    enrichment_items,
    enrichment_state,
    provider_calls,
    trade_tx,
    trades,
    tx_cache,
    wallet_signatures,
)
from src.solana.wallets.store import SourceSpec, ensure_source, insert_ignore
from tests.solana.test_provider_budget import PERIOD, Clock, _approval
from tests.solana.test_provider_budget import T0 as LEDGER_T0
from tests.solana.test_wallet_funding import ix, system_transfer, token_transfer
from tests.solana.test_wallet_intelligence import key
from tests.solana.test_wallet_trades import event, logs_line

T0 = LEDGER_T0
SOL = 1_000_000_000
TIP = "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5"
SWAP = key("enrich-swap-program", on_curve=False)
WALLET = key("enrich-wallet")
OTHER = key("enrich-other")
MINT = key("enrich-mint", on_curve=False)
MINT_22 = key("enrich-mint-22", on_curve=False)
SECOND = key("enrich-second")
MINT_B = key("enrich-mint-b", on_curve=False)
SHA = "a" * 40
PLAN = LedgerPlan(
    day_reserved_limit=20_000,
    month_reserved_limit=600_000,
    consumer_day_limits={"DISCOVERY": 2_000, "WALLET_INTEL": 1_000},
)
JOURNAL = SourceSpec(
    source_key="fixture:enrich-journal",
    kind="FIXTURE",
    label="SYNTHETIC journal trades (enrichment tests)",
    fingerprint="1" * 64,
    provenance={"note": "synthetic"},
    is_fixture=True,
)


# --- building node answers ----------------------------------------------------------


def ata(wallet: str, mint: str, program: str = SPL_TOKEN_PROGRAM) -> str:
    return associated_token_address(wallet, mint, program)


def balance(index: int, mint: str, owner: str, amount: int) -> dict[str, Any]:
    return {
        "accountIndex": index,
        "mint": mint,
        "owner": owner,
        "uiTokenAmount": {"amount": str(amount), "decimals": 6},
    }


def node_tx(
    label: str,
    wallet: str,
    mint: str,
    *,
    slot: int,
    kind: str = "trade",
    payloads: Sequence[bytes] = (),
    pre: int = 0,
    post: int = 0,
    tip: int = 0,
    payer: str | None = None,
    failed: bool = False,
    truncated: bool = False,
    program: str = SPL_TOKEN_PROGRAM,
    logs: Sequence[str] | None = None,
    account: str | None = None,
    owner: str | None = None,
) -> dict[str, Any]:
    """A getTransaction answer (json encoding) touching `wallet`'s token account
    (its associated one unless `account` names another; `owner` is the owner
    the token balances name, the wallet unless given)."""
    account = account or ata(wallet, mint, program)
    other_account = ata(OTHER, mint, program)
    fee_payer = payer or wallet
    keys = list(
        dict.fromkeys(
            [
                fee_payer,
                wallet,
                account,
                other_account,
                OTHER,
                mint,
                PUMP_FUN_PROGRAM,
                SYSTEM_PROGRAM,
                program,
                SWAP,
                TIP,
            ]
        )
    )
    instructions: list[dict[str, Any]] = []
    if kind == "trade":
        instructions.append(
            ix(keys, PUMP_FUN_PROGRAM, [wallet, account, mint], b58encode(b"\x66" * 8))
        )
    elif kind == "transfer":
        instructions.append(ix(keys, program, [other_account, account, OTHER], token_transfer(1)))
    elif kind == "swap":
        instructions.append(ix(keys, SWAP, [wallet, account, mint], b58encode(b"\x01" * 8)))
    if tip:
        instructions.append(ix(keys, SYSTEM_PROGRAM, [wallet, TIP], system_transfer(tip)))
    if logs is None:
        logs = []
        if kind == "trade":
            logs = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: Buy"]
            logs += ["Program data: " + base64.b64encode(p).decode() for p in payloads]
            logs += [f"Program {PUMP_FUN_PROGRAM} success"]
    logs = list(logs)
    if truncated:
        logs.append("Log truncated")
    index = keys.index(account)
    lamports = [10 * SOL] * len(keys)
    return {
        "slot": slot,
        "blockTime": int((T0 + timedelta(seconds=slot)).timestamp()),
        "version": "legacy",
        "meta": {
            "err": {"InstructionError": [0, "Custom"]} if failed else None,
            "fee": 5_000,
            "preBalances": lamports,
            "postBalances": lamports,
            "innerInstructions": [],
            "loadedAddresses": {"writable": [], "readonly": []},
            "preTokenBalances": [balance(index, mint, owner or wallet, pre)],
            "postTokenBalances": [balance(index, mint, owner or wallet, post)],
            "logMessages": logs,
        },
        "transaction": {
            "signatures": [signature(label)],
            "message": {
                "header": {"numRequiredSignatures": 2 if fee_payer != wallet else 1},
                "accountKeys": keys,
                "instructions": instructions,
            },
        },
    }


def listing(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "signature": raw["transaction"]["signatures"][0],
        "slot": raw["slot"],
        "blockTime": raw["blockTime"],
        "err": raw["meta"]["err"],
        "confirmationStatus": "finalized",
    }


class Chain:
    """Synthetic chain state served newest first, like the node."""

    def __init__(self) -> None:
        self.histories: dict[str, list[dict[str, Any]]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.accounts: dict[str, dict[str, Any] | None] = {}

    def add(self, raw: dict[str, Any], *accounts: str) -> str:
        sig = str(raw["transaction"]["signatures"][0])
        self.transactions[sig] = raw
        for account in accounts:
            items = self.histories.setdefault(account, [])
            items.append(listing(raw))
            items.sort(key=lambda item: (-int(item["slot"]), item["signature"]))
        return sig


class EnrichPort:
    """An in-memory provider port; `faults` raises per (method, address) in turn."""

    def __init__(
        self,
        chain: Chain,
        faults: Mapping[tuple[str, str], Sequence[BaseException]] | None = None,
    ) -> None:
        self.chain = chain
        self.faults = {k: list(v) for k, v in (faults or {}).items()}
        self.calls: list[tuple[str, Any]] = []
        self.asked_versions: list[int] = []

    def _fault(self, method: str, address: str) -> None:
        queue = self.faults.get((method, address)) or self.faults.get((method, "*"))
        if queue:
            raise queue.pop(0)

    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object:
        self.calls.append(("signatures", address))
        self._fault("signatures", address)
        items = self.chain.histories.get(address, [])
        start = 0
        if before is not None:
            start = next(i for i, item in enumerate(items) if item["signature"] == before) + 1
        return [dict(item) for item in items[start : start + limit]]

    async def transaction(
        self, sig: str, *, commitment: str, max_supported_version: int = 0
    ) -> Mapping[str, Any] | None:
        assert commitment == "finalized"
        self.calls.append(("transaction", sig))
        self.asked_versions.append(max_supported_version)
        self._fault("transaction", sig)
        found = self.chain.transactions.get(sig)
        version = None if found is None else found.get("version")
        if type(version) is int and version > max_supported_version:
            raise UnsupportedTransactionVersion("UNSUPPORTED_TRANSACTION_VERSION")
        return found

    async def multiple_accounts(self, addresses: Sequence[str]) -> Sequence[object]:
        self.calls.append(("accounts", tuple(addresses)))
        self._fault("accounts", addresses[0])
        return [self.chain.accounts.get(item) for item in addresses]

    def count(self, kind: str) -> int:
        return sum(1 for item in self.calls if item[0] == kind)


# --- the scenario -------------------------------------------------------------------


def scenario() -> tuple[Chain, dict[str, str]]:
    """WALLET traded MINT: the journal saw only its sell. The token account's
    history also holds the buy (with a tip), a transfer in, a failed
    transaction and a later swap by another program."""
    chain = Chain()
    chain.accounts[MINT] = {"owner": SPL_TOKEN_PROGRAM, "executable": False, "lamports": 1}
    chain.accounts[MINT_22] = {"owner": TOKEN_2022_PROGRAM, "executable": False, "lamports": 1}
    account = ata(WALLET, MINT)
    sigs = {
        "buy": chain.add(
            node_tx(
                "enrich-buy",
                WALLET,
                MINT,
                slot=100,
                payloads=[event(WALLET, MINT, buy=True, sol=SOL // 2, tokens=1_000, fee=5_000)],
                pre=0,
                post=1_000,
                tip=10_000,
            ),
            account,
        ),
        "in": chain.add(
            node_tx(
                "enrich-in",
                WALLET,
                MINT,
                slot=150,
                kind="transfer",
                pre=1_000,
                post=1_500,
                payer=OTHER,
            ),
            account,
        ),
        "sell": chain.add(sell_tx(), account),
        "failed": chain.add(
            node_tx("enrich-failed", WALLET, MINT, slot=350, failed=True, pre=0, post=0), account
        ),
        "swap": chain.add(
            node_tx("enrich-swap", WALLET, MINT, slot=400, kind="swap", pre=0, post=200), account
        ),
    }
    return chain, sigs


def sell_payload() -> bytes:
    return event(WALLET, MINT, buy=False, sol=9 * SOL // 10, tokens=1_500, fee=9_000)


def sell_tx() -> dict[str, Any]:
    # The same logs a logsSubscribe journal line holds (`logs_line`).
    line = json.loads(logs_line("enrich-sell", 300, [sell_payload()]))
    return node_tx(
        "enrich-sell",
        WALLET,
        MINT,
        slot=300,
        pre=1_500,
        post=0,
        logs=line["entry"]["raw"]["value"]["logs"],
    )


async def seed_journal(sessions: Any, *lines: str) -> int:
    """Journal trades as the import stores them."""
    added = 0
    async with sessions.begin() as session:
        await ensure_source(session, JOURNAL, T0)
        for line in lines:
            result = tr.decode_line(line.encode())
            for trade in result.trades:
                added += int(
                    await insert_ignore(
                        session,
                        trades,
                        tr.trade_row(
                            trade, source_key=JOURNAL.source_key, imported_at=T0, is_fixture=True
                        ),
                        ["chain", "signature", "event_index"],
                    )
                )
    return added


async def seed_default(sessions: Any) -> None:
    await seed_journal(sessions, logs_line("enrich-sell", 300, [sell_payload()]))


async def ledger(ledger_db: Callable[[], Any], clock: Clock) -> SharedBudget:
    sessions = await ledger_db()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    return SharedBudget(
        sessions, ledger_id=ledger_id, clock_source=clock, monotonic=clock.monotonic
    )


async def window(
    budget: SharedBudget, approval_id: str, *, credits: int = 500, wallets: int = 20
) -> None:
    await budget.issue(
        _approval(
            approval_id,
            wallet_limit=wallets,
            request_limit=credits // 10 + 20,
            credit_limit=credits,
        )
    )
    await budget.activate(approval_id, actor="test")


def enrich_pass(
    wallet_sessions: Any,
    budget: SharedBudget,
    port: Any,
    clock: Clock,
    batch: UUID,
    approval_id: str,
    **extra: Any,
) -> en.EnrichmentPass:
    return en.EnrichmentPass(
        wallet_sessions,
        BudgetedPort(port, budget, approval_id=approval_id, clock=clock),
        batch_id=batch,
        source=en.FIXTURE_SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=clock.monotonic,
        **extra,
    )


async def rows(sessions: Any, table: Any, *where: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table).where(*where))).all())


async def prepared(wallet_sessions: Any) -> UUID:
    result = await en.prepare_batch(wallet_sessions, now=T0, fixture=True)
    return UUID(result["batch_id"])


# --- one transaction ------------------------------------------------------------------


def test_a_journal_trade_and_the_fetched_transaction_have_one_key():
    """No double capture: the journal's decoder and the transaction reader name
    one trade by the same (signature, event index) with the same digest."""
    (journal,) = tr.decode_line(logs_line("enrich-sell", 300, [sell_payload()]).encode()).trades
    facts, _ = en.trade_facts(
        sell_tx(), wallet=WALLET, mint=MINT, finality="FINALIZED", received_at=T0, is_fixture=True
    )
    (fetched,) = facts.trades
    assert (fetched.signature, fetched.index, fetched.digest) == (
        journal.signature,
        journal.index,
        journal.digest,
    )
    assert facts.classification == "TRADE" and facts.token_delta == -1_500


def test_fees_tips_transfers_and_unsupported_movements_are_read_as_stated():
    chain, sigs = scenario()

    def facts(name: str) -> en.TxFacts:
        result, _ = en.trade_facts(
            chain.transactions[sigs[name]],
            wallet=WALLET,
            mint=MINT,
            finality="FINALIZED",
            received_at=T0,
            is_fixture=True,
        )
        return result

    buy = facts("buy")
    assert (buy.classification, buy.network_fee, buy.wallet_paid_fee) == ("TRADE", 5_000, True)
    assert (buy.tips, buy.tip_accounts, buy.token_delta) == (10_000, (TIP,), 1_000)
    moved = facts("in")
    assert moved.classification == "TRANSFER_IN" and moved.token_delta == 500
    assert moved.wallet_paid_fee is False  # sponsored: not the wallet's cost
    swap = facts("swap")
    assert swap.classification == "UNSUPPORTED"
    assert swap.detail["reason"] == "TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM"
    assert facts("failed").classification == "FAILED"
    cut = node_tx(
        "enrich-cut",
        WALLET,
        MINT,
        slot=500,
        payloads=[event(WALLET, MINT, buy=True, sol=SOL, tokens=10)],
        post=10,
        truncated=True,
    )
    truncated, _ = en.trade_facts(
        cut, wallet=WALLET, mint=MINT, finality="FINALIZED", received_at=T0, is_fixture=True
    )
    assert truncated.classification == "UNSUPPORTED" and truncated.trades == ()
    assert truncated.detail["reason"] == "LOG_TRUNCATED"


# --- selection ------------------------------------------------------------------------


def perf_doc(address: str, **values: Any) -> dict[str, Any]:
    base = {
        "address": address,
        "trades": 4,
        "mints": 1,
        "positions_closed": 0,
        "positions_open": 0,
        "sells_without_buy": 0,
        "bot_like": False,
        "hold_seconds_median": None,
        "realized_pnl_lamports": 0,
    }
    return {**base, **values}


def test_the_selection_is_reasoned_spread_over_patterns_and_never_by_result():
    docs = []
    for index in range(40):
        docs.append(
            perf_doc(
                key(f"sel-{index}"),
                trades=10 + index,
                mints=index % 7,
                positions_closed=index % 6,
                sells_without_buy=int(index % 5 == 0),
                positions_open=index % 2,
                bot_like=index % 4 == 0,
                hold_seconds_median=float(index * 10),
            )
        )
    docs.append(perf_doc(key("sel-pda", on_curve=False), sells_without_buy=3, mints=9))
    chosen = en.select_wallets(docs)
    assert len(chosen) == 20
    assert sum(c.comparison_sample for c in chosen) == 4
    assert len({c.address for c in chosen}) == 20
    assert key("sel-pda", on_curve=False) not in {c.address for c in chosen}
    primary = [c for c in chosen if not c.comparison_sample]
    assert all(c.reasons and c.priority > 0 for c in primary)
    assert len({c.pattern for c in primary}) >= 3  # spread, not one kind of trader
    # Deterministic, and a different result changes nothing.
    rich = [{**d, "realized_pnl_lamports": 10**12 * i} for i, d in enumerate(docs)]
    assert en.select_wallets(rich) == chosen
    assert en.select_wallets(list(reversed(docs))) == chosen
    assert all("PNL" not in reason for c in chosen for reason in c.reasons)


async def test_a_batch_queues_wallets_and_items_once(wallet_sessions):
    await seed_default(wallet_sessions)
    result = await en.prepare_batch(wallet_sessions, now=T0, fixture=True)
    assert result["items"] == 1 and result["wallets"][0]["address"] == WALLET
    assert "MISSING_COST_BASIS" in result["wallets"][0]["reasons"]
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.reason, item.state) == ("SELL_WITHOUT_BUY", "PENDING")
    queued = await rows(wallet_sessions, analysis_queue)
    assert [q.note for q in queued] == [en.QUEUE_NOTE]
    with pytest.raises(en.EnrichmentRefused, match="ENRICHMENT_BATCH_OPEN"):
        await en.prepare_batch(wallet_sessions, now=T0, fixture=True)
    plan = await en.cost_plan(wallet_sessions, UUID(result["batch_id"]))
    assert plan["accounts_requests"] == 1 and plan["listing_requests_minimum"] == 1
    assert plan["reserved_credits_expected"] == 1 + 10 + 15


# --- one pass -------------------------------------------------------------------------


async def test_a_pass_adds_the_missing_history_without_any_duplicate(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, sigs = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason is None and report.exhausted
    # One account read, one listing, three fetches: the journal's sell and the
    # failed transaction are never fetched.
    assert (port.count("accounts"), port.count("signatures"), port.count("transaction")) == (
        1,
        1,
        3,
    )
    fetched = {call[1] for call in port.calls if call[0] == "transaction"}
    assert fetched == {sigs["buy"], sigs["in"], sigs["swap"]}
    stored = await rows(wallet_sessions, trades)
    assert sorted(row.side for row in stored) == ["BUY", "SELL"]  # the buy added once
    facts = {row.signature: row for row in await rows(wallet_sessions, trade_tx)}
    assert facts[sigs["buy"]].classification == "TRADE" and facts[sigs["buy"]].tips == 10_000
    assert facts[sigs["in"]].classification == "TRANSFER_IN"
    assert facts[sigs["swap"]].classification == "UNSUPPORTED"
    assert len(await rows(wallet_sessions, tx_cache)) == 3
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.account_confirmed, item.trades_added) == ("DONE", True, 1)
    assert (item.known, item.fetched, item.failed_listed, item.unsupported) == (1, 3, 1, 1)
    (queued,) = await rows(wallet_sessions, analysis_queue)
    assert queued.state == "DONE"
    (run,) = await rows(wallet_sessions, analysis_runs)
    assert run.profile == "TRADE_ENRICH" and run.status == "FINISHED"
    assert len(await rows(wallet_sessions, provider_calls)) == 5
    assert (await budget.approval("ENRICH_W1"))["state"] == "CONSUMED"
    # The performance now sees the buy, the tip, the transfer and the swap.
    async with wallet_sessions() as session:
        tx_rows, complete = await en.wallet_enrichment(session, WALLET)
    book = perf.wallet_performance(
        WALLET, [r._mapping for r in stored], tx_rows=tx_rows, complete_mints=complete
    )
    assert book["sells_without_buy"] == 0
    assert book["transfers_in"] == 1 and book["unsupported_movements"] == 1
    assert book["network_costs_known_lamports"] == 15_000
    assert book["history"] == "INCOMPLETE"
    # A second pass over the same batch asks the provider nothing more.
    await window(budget, "ENRICH_W2")
    again = EnrichPort(chain)
    second = await enrich_pass(
        wallet_sessions, budget, again, clock, batch, "ENRICH_W2"
    ).run_items()
    assert second.exhausted and again.calls == []


async def test_an_interrupted_pass_resumes_where_it_stopped_and_pays_nothing_twice(
    wallet_sessions, ledger_db, monkeypatch
):
    monkeypatch.setattr(en, "PAGE_SIZE", 2)
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, sigs = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    # 1 + 10 + 10: the account read and two pages (one step), then spent.
    await window(budget, "ENRICH_W1", credits=21)
    port = EnrichPort(chain)
    first = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert first.stop_reason == "BUDGET:APPROVAL_EXHAUSTED"
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert item.state == "LISTED" and not item.reached_start and item.pages_read == 2
    assert (await budget.approval("ENRICH_W1"))["state"] == "CONSUMED"
    await window(budget, "ENRICH_W2")
    rest = EnrichPort(chain)
    second = await enrich_pass(wallet_sessions, budget, rest, clock, batch, "ENRICH_W2").run_items()
    assert second.exhausted
    every = [c[1] for c in port.calls + rest.calls if c[0] == "transaction"]
    assert sorted(every) == sorted({sigs["buy"], sigs["in"], sigs["swap"]})  # each once
    pages = [c for c in port.calls + rest.calls if c[0] == "signatures"]
    assert len(pages) == 3  # 5 entries at 2 a page: never a page read twice
    assert rest.count("accounts") == 0
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert item.state == "DONE" and item.account_confirmed


async def test_a_failing_item_is_isolated_and_the_others_go_on(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    await seed_journal(
        wallet_sessions,
        logs_line(
            "enrich-second-sell", 700, [event(SECOND, MINT_B, buy=False, sol=SOL, tokens=10)]
        ),
    )
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    chain.accounts[MINT_B] = {"owner": SPL_TOKEN_PROGRAM, "executable": False, "lamports": 1}
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    broken = ata(SECOND, MINT_B)
    port = EnrichPort(chain, faults={("signatures", broken): [TimeoutError("synthetic")] * 5})
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason is None and report.exhausted
    states = {
        (r.wallet, r.state, r.attempts) for r in await rows(wallet_sessions, enrichment_items)
    }
    assert (WALLET, "DONE", 0) in states
    assert (SECOND, "FAILED", en.MAX_ITEM_ATTEMPTS) in states
    assert report.failed_items == [{"wallet": SECOND, "mint": MINT_B}]
    assert sum(1 for c in port.calls if c == ("signatures", broken)) == en.MAX_ITEM_ATTEMPTS
    notes = {r.address: r.note for r in await rows(wallet_sessions, analysis_queue)}
    assert notes[SECOND].endswith("FAILED_ITEMS") and notes[WALLET].endswith(":OK")


async def test_a_provider_outage_ends_the_pass_after_three_failures_in_a_row(
    wallet_sessions, ledger_db
):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain, faults={("accounts", "*"): [TimeoutError("down")] * 10})
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason == "PROVIDER_UNAVAILABLE"
    assert port.count("accounts") == 3  # never more than three in a row
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert item.state == "FAILED"  # its attempts are spent: named, not retried
    assert (await budget.approval("ENRICH_W1"))["state"] == "CONSUMED"


async def test_a_rate_limit_halts_the_window_at_once(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    halt = ProviderHalt("PROVIDER_RATE_LIMITED")
    port = EnrichPort(chain, faults={("signatures", "*"): [halt]})
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason == "PROVIDER_RATE_LIMITED"
    assert port.count("signatures") == 1 and port.count("transaction") == 0
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert item.attempts == 0 and item.state == "PENDING"  # resumes in a later window


async def test_the_real_transport_429_reaches_the_pass_as_a_rate_limit(wallet_sessions, ledger_db):
    from src.solana.wallets.helius import GuardedTransport, HeliusEndpoint, HeliusProviderPort
    from src.solana.wallets.simulated import SimulatedHelius, SimulatedScenario

    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    sim_scenario = SimulatedScenario()
    sim_scenario.histories.update(chain.histories)
    sim_scenario.transactions.update(chain.transactions)
    sim_scenario.accounts.update({k: v for k, v in chain.accounts.items() if v is not None})
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    endpoint = HeliusEndpoint("dummy-secret-0123456789abcdef")
    sim = SimulatedHelius(
        sim_scenario, clock=clock, faults={"getSignaturesForAddress": ["rate_limit"]}
    )
    port = HeliusProviderPort(
        GuardedTransport(sim, endpoint, clock=clock),
        endpoint,
        max_requests=50,
        duration_seconds=1800,
    )
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason == "PROVIDER_RATE_LIMITED"
    assert [method for method, _ in sim.requests] == [
        "getMultipleAccounts",
        "getSignaturesForAddress",
    ]


async def test_one_window_runs_once_and_a_second_consumer_is_refused(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await budget.claim("ENRICH_W1", run_token="someone-else", actor="test")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.stop_reason is not None and report.stop_reason.startswith("BUDGET:")
    assert port.calls == []
    with pytest.raises(BudgetRefused, match="APPROVAL_ALREADY_USED_IN_THIS_MEMORY"):
        await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()


async def test_a_stop_request_ends_the_pass_before_the_next_request(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    flag: list[str] = []

    async def progress(wallet: str, mint: str) -> None:
        flag.append("STOP_REQUESTED")

    report = await enrich_pass(
        wallet_sessions,
        budget,
        port,
        clock,
        batch,
        "ENRICH_W1",
        stop_requested=lambda: flag[0] if flag else None,
        on_progress=progress,
    ).run_items()
    assert report.stop_reason == "STOP_REQUESTED"
    assert port.count("accounts") == 1 and port.count("signatures") == 0


# --- the controller -------------------------------------------------------------------


class Rig:
    """A controller over a fixture ledger, a fake clock and real passes."""

    def __init__(
        self,
        tmp_path: Path,
        wallet_sessions: Any,
        budget: SharedBudget,
        clock: Clock,
        chain: Chain,
        *,
        outcomes: list[Any] | None = None,
        sntp_offset: float = 0.05,
    ) -> None:
        self.tmp_path, self.wallet_sessions, self.budget = tmp_path, wallet_sessions, budget
        self.clock, self.chain = clock, chain
        self.outcomes = outcomes  # forced window ends instead of real passes
        self.sntp_offset = sntp_offset
        self.windows: list[str] = []
        self.ports: list[EnrichPort] = []
        self.slept: list[float] = []
        self.on_sleep: Callable[[], None] | None = None
        self.directory = tmp_path / "state"
        es.private_dir(self.directory)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.move(seconds=seconds)
        if self.on_sleep is not None:
            self.on_sleep()

    async def read_clock(self) -> es.ClockReading:
        return es.ClockReading(self.sntp_offset, "test sntp", self.clock())

    async def executor(
        self,
        window_id: str,
        *,
        budget: SharedBudget,
        batch_id: UUID,
        reading: es.ClockReading,
        stop_requested: Callable[[], str | None],
        on_progress: Callable[[str, str], Any],
    ) -> es.WindowOutcome:
        self.windows.append(window_id)
        if self.outcomes is not None:
            forced: Any = self.outcomes.pop(0) if self.outcomes else "STOP_REQUESTED"
            summary: dict[str, Any] = {}
            if isinstance(forced, tuple):  # (stop reason, pass summary)
                forced, summary = forced
            await budget.claim(window_id, run_token=f"t-{window_id}", actor="test")
            await budget.finish(window_id, actor=f"t-{window_id}")
            self.clock.move(seconds=60)
            return es.WindowOutcome(forced, False, summary)
        port = EnrichPort(self.chain)
        self.ports.append(port)
        info = await self.budget.approval(window_id)
        assert info is not None
        report = await en.EnrichmentPass(
            self.wallet_sessions,
            BudgetedPort(
                port,
                budget,
                approval_id=window_id,
                clock=self.clock,
                reserved=await es.window_reservation(budget, window_id),  # as `real_window` does
            ),
            batch_id=batch_id,
            source=en.FIXTURE_SOURCE,
            ledger_id=budget.ledger_id,
            clock=self.clock,
            monotonic=self.clock.monotonic,
            stop_requested=stop_requested,
            on_progress=on_progress,
        ).run_items()
        self.clock.move(seconds=60)
        return es.WindowOutcome(report.stop_reason, report.exhausted, report.summary())

    def controller(self, series_id: str = "RH_WALLET_ENRICHMENT_SERIES_01") -> es.Controller:
        return es.Controller(
            series_id=series_id,
            code_sha=SHA,
            budget_factory=lambda: self.budget,
            wallet_sessions=self.wallet_sessions,
            directory=self.directory,
            executor=self.executor,
            clock=self.clock,
            sleep=self.sleep,
            read_clock=self.read_clock,
            is_fixture=True,
            pid=4242,
        )


async def series(
    budget: SharedBudget,
    batch: UUID,
    clock: Clock,
    *,
    days: int = 7,
    day_credits: int = 1_000,
    total_credits: int = 7_000,
) -> None:
    await budget.issue(
        es.series_spec(
            "RH_WALLET_ENRICHMENT_SERIES_01",
            code_sha=SHA,
            batch_id=batch,
            starts_at=clock(),
            days=days,
            issued_by="operator",
            day_credits=day_credits,
            total_credits=total_credits,
        )
    )


async def rig_for(
    tmp_path: Path, wallet_sessions: Any, ledger_db: Any, **options: Any
) -> tuple[Rig, UUID]:
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    series_options = options.pop("series", {})
    await series(budget, batch, clock, **series_options)
    return Rig(tmp_path, wallet_sessions, budget, clock, chain, **options), batch


def test_series_terms_refuse_caps_above_the_order():
    batch = UUID(int=1)
    with pytest.raises(es.SeriesRefused, match="SERIES_DAYS_OUT_OF_RANGE"):
        es.series_terms(
            SHA, batch_id=batch, days=8, wallets=20, day_credits=1000, total_credits=7000
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_DAY_CREDITS_OUT_OF_RANGE"):
        es.series_terms(
            SHA, batch_id=batch, days=7, wallets=20, day_credits=1001, total_credits=7000
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_TOTAL_CREDITS_OUT_OF_RANGE"):
        es.series_terms(
            SHA, batch_id=batch, days=7, wallets=20, day_credits=1000, total_credits=7001
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_WALLETS_OUT_OF_RANGE"):
        es.series_terms(
            SHA, batch_id=batch, days=7, wallets=21, day_credits=1000, total_credits=7000
        )
    with pytest.raises(es.SeriesRefused, match="SERIES_NOT_OPEN_IN_CODE"):
        es.series_spec(
            "RH_WALLET_ENRICHMENT_SERIES_04",
            code_sha=SHA,
            batch_id=batch,
            starts_at=T0,
            days=1,
            issued_by="x",
            total_credits=1000,
        )
    terms = es.series_terms(
        SHA, batch_id=batch, days=7, wallets=20, day_credits=1000, total_credits=7000
    )
    assert terms["trade_release"] == "NOT_GRANTED" and terms["lower_ledger_limits_bind"]


async def test_the_controller_runs_the_batch_to_its_end_and_reports_it(
    tmp_path, wallet_sessions, ledger_db
):
    rig, batch = await rig_for(tmp_path, wallet_sessions, ledger_db)
    code = await rig.controller().run()
    assert code == 0
    assert rig.windows == ["RH_WALLET_ENRICHMENT_SERIES_01_W001"]
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason, state.batch_id) == ("STOPPED", "BATCH_COMPLETE", batch)
    assert state.current_wallet == WALLET and state.progress_at is not None
    status = json.loads((rig.directory / es.STATUS_FILE).read_text())
    assert status["state"] == "STOPPED" and status["pid"] == 4242
    events = [row["event"] for row in es.read_journal(rig.directory / es.JOURNAL_FILE)]
    assert events.count("WINDOW_STARTED") == events.count("WINDOW_ENDED") == 1
    window = await rig.budget.approval("RH_WALLET_ENRICHMENT_SERIES_01_W001")
    assert window is not None and window["state"] == "CONSUMED"
    # The series day cap binds below the ledger's: whole requests only. The
    # request cap is what those credits pay for at the cheapest method (1 credit,
    # getMultipleAccounts), independent of the credit cap (RH-WALLET-INTELLIGENCE-
    # OPTIMIZATION-02; it was credits / 10).
    assert window["credit_limit"] == 1_000
    assert window["request_limit"] == es.window_request_limit(1_000) == 1_000


async def test_a_spent_day_pauses_and_the_next_utc_day_continues(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    monkeypatch.setattr(en, "PAGE_SIZE", 2)
    rig, _ = await rig_for(
        tmp_path, wallet_sessions, ledger_db, series={"day_credits": 50, "total_credits": 350}
    )
    code = await rig.controller().run()
    assert code == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    states = [row.get("state") for row in journal if row["event"] == "STATE"]
    assert "WAITING_FOR_BUDGET" in states
    starts = [row for row in journal if row["event"] == "WINDOW_STARTED"]
    days = {datetime.fromisoformat(row["at"]).date() for row in starts}
    assert len(days) >= 2  # continued after the UTC day changed
    assert all(int(row["credits"]) <= 50 for row in starts)
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert state.reason == "BATCH_COMPLETE"
    every = [c[1] for p in rig.ports for c in p.calls if c[0] == "transaction"]
    assert len(every) == len(set(every)) == 3  # no repetition across windows


async def test_a_rate_limit_cools_down_and_then_goes_on(tmp_path, wallet_sessions, ledger_db):
    rig, _ = await rig_for(
        tmp_path,
        wallet_sessions,
        ledger_db,
        outcomes=["PROVIDER_RATE_LIMITED", "PROVIDER_RATE_LIMITED", "STOP_REQUESTED"],
    )
    code = await rig.controller().run()
    assert code == 0 and len(rig.windows) == 3
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    cool = [r for r in journal if r["event"] == "STATE" and r.get("state") == "COOLDOWN"]
    assert [r["cooldown"] for r in cool] == [900.0, 1_800.0]
    assert sum(rig.slept) >= 2_700


async def test_an_outage_backs_off_and_a_safety_stop_ends_the_operation(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(
        tmp_path,
        wallet_sessions,
        ledger_db,
        outcomes=["PROVIDER_UNAVAILABLE", "PROVIDER_UNAVAILABLE", "PROVIDER_AUTH_REFUSED"],
    )
    code = await rig.controller().run()
    assert code == 1 and len(rig.windows) == 3
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    backoff = [r.get("backoff") for r in journal if r.get("state") == "RECOVERING"]
    assert backoff == [60.0, 120.0]
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("ERROR", "PROVIDER_AUTH_REFUSED")
    # An ERROR is never passed over by a plain start.
    with pytest.raises(es.SeriesRefused, match="PREVIOUS_ERROR"):
        es.start_check(rig.directory, acknowledge_error=False)
    assert es.start_check(rig.directory, acknowledge_error=True) is None


async def test_the_stop_file_and_a_revoked_series_stop_it(tmp_path, wallet_sessions, ledger_db):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db)
    (rig.directory / es.STOP_FILE).write_text("stop\n")
    assert await rig.controller().run() == 0
    assert rig.windows == []
    (rig.directory / es.STOP_FILE).unlink()
    await rig.budget.finish(
        "RH_WALLET_ENRICHMENT_SERIES_01", actor="operator", state=ApprovalState.REVOKED
    )
    assert await rig.controller().run() == 0
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert (state.state, state.reason) == ("STOPPED", "SERIES_REVOKED")
    assert rig.windows == []


async def test_a_stop_while_waiting_ends_the_wait(tmp_path, wallet_sessions, ledger_db):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db, outcomes=["PROVIDER_RATE_LIMITED"])
    rig.on_sleep = lambda: (rig.directory / es.STOP_FILE).write_text("stop\n")
    assert await rig.controller().run() == 0
    assert len(rig.windows) == 1 and len(rig.slept) == 1


async def test_a_host_clock_off_by_more_than_a_second_is_an_error(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db, sntp_offset=1.5)
    assert await rig.controller().run() == 1
    assert rig.windows == []
    (state,) = await rows(wallet_sessions, enrichment_state)
    assert state.reason.startswith("HOST_CLOCK_OFF")


async def test_a_stale_ledger_watermark_is_confirmed_by_the_clock_reading(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db, outcomes=["STOP_REQUESTED"])
    # A quiet day: the ledger has not ticked for 8 h (a fresh process).
    rig.clock.jump(hours=8)
    rig.budget = SharedBudget(
        rig.budget.sessions,
        ledger_id=rig.budget.ledger_id,
        clock_source=rig.clock,
        monotonic=rig.clock.monotonic,
    )
    assert await rig.controller().run() == 0
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    assert any(r["event"] == "CLOCK_CONFIRMED" for r in journal)
    assert len(rig.windows) == 1


async def test_a_window_left_open_by_a_crash_is_waited_out_never_reused(
    tmp_path, wallet_sessions, ledger_db
):
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db, outcomes=["STOP_REQUESTED"])
    spec = es.window_spec(
        "RH_WALLET_ENRICHMENT_SERIES_01",
        1,
        credits=100,
        wallets=20,
        now=rig.clock(),
        issued_by="wallet-enrichment",
    )
    await rig.budget.issue(spec)
    await rig.budget.activate(spec.approval_id, actor="wallet-enrichment")
    await rig.budget.claim(spec.approval_id, run_token="crashed-window", actor="crashed-window")
    assert await rig.controller().run() == 0
    assert rig.windows == ["RH_WALLET_ENRICHMENT_SERIES_01_W002"]
    journal = es.read_journal(rig.directory / es.JOURNAL_FILE)
    assert any(r["event"] == "WINDOW_LEFT_OPEN_EXPIRED" for r in journal)
    assert sum(rig.slept) >= es.WINDOW_SECONDS


def test_only_one_controller_holds_the_lock(tmp_path):
    directory = tmp_path / "state"
    with es.single_controller(directory):
        with pytest.raises(es.SeriesRefused, match="CONTROLLER_ALREADY_RUNNING"):
            with es.single_controller(directory):
                pass
    with es.single_controller(directory):
        pass


async def test_the_allowance_takes_the_lowest_cap(ledger_db):
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    status = await budget.status()
    terms = es.series_terms(
        SHA, batch_id=UUID(int=1), days=7, wallets=20, day_credits=1_000, total_credits=7_000
    )
    room = es.allowance(status, [], terms, clock())
    assert room["available"] == 1_000
    assert room["caps"]["CONSUMER_DAY"] == 1_000 and room["caps"]["BILLING"] == 1_000
    small = es.series_terms(
        SHA, batch_id=UUID(int=1), days=7, wallets=20, day_credits=55, total_credits=55
    )
    room = es.allowance(status, [], small, clock())
    assert room["available"] == 50  # whole requests only
    ended = {
        **status,
        "billing_periods": [{**p, "running": False} for p in status["billing_periods"]],
    }
    late = es.allowance(ended, [], terms, datetime(2027, 1, 7, tzinfo=UTC))
    assert late["available"] == 0 and late["binding"] == "BILLING"


async def test_the_enrichment_progress_is_readable_for_the_dashboard(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    before = await en.batch_progress(wallet_sessions)
    assert before is not None and before["items"] == {"PENDING": 1}
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    after = await en.batch_progress(wallet_sessions, batch)
    assert after is not None
    assert after["items"] == {"DONE": 1} and after["trades_added"] == 1
    assert after["passes"] == 1 and after["account_confirmed"] == 1
    assert after["wallets"][0]["state"] == "DONE"


async def test_an_unconfirmed_token_account_is_named(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    chain.histories[ata(WALLET, MINT)] = []  # the derived account shows nothing
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.account_confirmed, item.note) == (
        "DONE",
        False,
        "TOKEN_ACCOUNT_NOT_CONFIRMED",
    )
    async with wallet_sessions() as session:
        _, complete = await en.wallet_enrichment(session, WALLET)
    assert complete == frozenset()


async def test_a_mint_without_a_token_program_is_skipped_and_named(wallet_sessions, ledger_db):
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    chain.accounts[MINT] = None
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    report = await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    assert report.exhausted and port.count("signatures") == 0
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert (item.state, item.note) == ("SKIPPED", "MINT_ACCOUNT_NOT_FOUND")


async def test_token_2022_mints_use_their_own_token_account(wallet_sessions, ledger_db):
    await seed_journal(
        wallet_sessions,
        logs_line("enrich-22-sell", 900, [event(WALLET, MINT_22, buy=False, sol=SOL, tokens=5)]),
    )
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W1").run_items()
    (item,) = await rows(wallet_sessions, enrichment_items)
    assert item.token_program == TOKEN_2022_PROGRAM
    assert item.token_account == ata(WALLET, MINT_22, TOKEN_2022_PROGRAM)
    assert ("signatures", ata(WALLET, MINT_22, TOKEN_2022_PROGRAM)) in port.calls


async def test_nothing_of_a_wallet_is_refetched_after_its_items_are_reset(
    wallet_sessions, ledger_db
):
    """Even a reset item never pays twice: listed signatures stay processed."""
    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    await enrich_pass(
        wallet_sessions, budget, EnrichPort(chain), clock, batch, "ENRICH_W1"
    ).run_items()
    async with wallet_sessions.begin() as session:
        await session.execute(
            update(enrichment_items).values(
                state="LISTED", reached_start=False, oldest_signature=None
            )
        )
    await window(budget, "ENRICH_W2")
    port = EnrichPort(chain)
    await enrich_pass(wallet_sessions, budget, port, clock, batch, "ENRICH_W2").run_items()
    assert port.count("transaction") == 0 and port.count("signatures") == 1
    assert len(await rows(wallet_sessions, wallet_signatures)) == 5


# --- dashboard, API, command line ------------------------------------------------------


async def test_the_dashboard_status_shows_progress_reason_quality_and_credits(
    tmp_path, wallet_sessions, ledger_db, live_sessions
):
    import httpx

    from src.solana.api import create_app
    from src.solana.wallets.tradeviews import enrichment_status

    empty = await enrichment_status(wallet_sessions, now=lambda: T0)
    assert empty["available"] and empty["controller"] is None and empty["batch"] is None
    rig, _ = await rig_for(tmp_path, wallet_sessions, ledger_db)
    assert await rig.controller().run() == 0
    status = await enrichment_status(wallet_sessions, now=rig.clock)
    controller = status["controller"]
    assert (controller["state"], controller["reason"]) == ("STOPPED", "BATCH_COMPLETE")
    assert controller["current_wallet"] == WALLET and controller["progress_at"]
    assert (status["wallets_selected"], status["wallets_done"], status["wallets_remaining"]) == (
        1,
        1,
        0,
    )
    quality = status["quality"]
    assert quality["transactions"] == {"TRADE": 1, "TRANSFER_IN": 1, "UNSUPPORTED": 1}
    assert quality["trades_added"] == 1 and quality["token_accounts_confirmed"] == 1
    credits = status["credits"]
    assert credits["requests"] == 5 and credits["reserved"] == 1 + 10 + 3 * 10
    assert status["last_pass"]["status"] == "FINISHED"
    # A controller that stops writing is never shown as running.
    async with wallet_sessions.begin() as session:
        await session.execute(update(enrichment_state).values(state="RUNNING"))
    later = rig.clock() + timedelta(minutes=10)
    silent = await enrichment_status(wallet_sessions, now=lambda: later)
    assert silent["controller"]["state"] == "NOT_REPORTING"
    assert silent["controller"]["reported_state"] == "RUNNING"
    app = create_app(live_sessions, wallet_sessions=wallet_sessions)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            served = await client.get("/api/solana/wallets/enrichment")
            assert served.status_code == 200 and served.json()["available"] is True
            assert (await client.post("/api/solana/wallets/enrichment")).status_code == 405
            found = (await client.get(f"/api/solana/wallets/{WALLET}/trades")).json()
            book = found["performance"]
            assert book["transfers_in"] == 1 and book["network_costs_known_lamports"] == 15_000


def test_the_controller_counts_as_a_provider_consumer():
    from src.solana.wallets.live import CONSUMER_PATTERNS, process_consumers

    listing = "\n".join(
        [
            "100 1 uv run python -m src.solana.wallets.enrichctl start --series-id S",
            "200 100 /usr/bin/python -m src.solana.wallets.enrichctl start --series-id S",
            "300 1 /usr/bin/python -m src.solana.wallets.live run --approval X",
            "400 1 /usr/bin/python -m src.solana.wallets.enrichctl status --series-id S",
        ]
    )
    assert "WALLET_ENRICHMENT" in CONSUMER_PATTERNS
    # Its own process and its parents are not; a pilot beside it is.
    assert process_consumers(200, listing) == [{"pid": 300, "kind": "WALLET_PILOT"}]
    # Seen from the pilot, the controller is another consumer.
    assert {"pid": 200, "kind": "WALLET_ENRICHMENT"} in process_consumers(300, listing)


async def test_the_command_line_refuses_without_confirmation_and_stops_by_file(tmp_path):
    environ = {"SOLANA_WALLET_ENRICHMENT_ROOT": str(tmp_path)}
    assert await es.run(["stop", "--series-id", "RH_WALLET_ENRICHMENT_SERIES_01"], environ) == 0
    stop = tmp_path / "wallet-enrichment" / "RH_WALLET_ENRICHMENT_SERIES_01" / es.STOP_FILE
    assert stop.exists()
    assert await es.run(["stop", "--series-id", "../../etc"], environ) == es.REFUSED_EXIT
    # Without a wallet database configured, nothing opens and nothing is called.
    assert await es.run(["preview"], {}) == es.REFUSED_EXIT


async def test_the_preview_reads_only(wallet_sessions):
    await seed_default(wallet_sessions)
    preview = await en.preview_batch(wallet_sessions, fixture=True)
    assert preview["wallets"][0]["address"] == WALLET and preview["items"] == 1
    assert preview["cost"]["reserved_credits_expected"] == 1 + 10 + 15
    assert await rows(wallet_sessions, analysis_queue) == []
    assert await rows(wallet_sessions, enrichment_items) == []


async def test_a_real_pass_refuses_a_memory_with_synthetic_enrichment_data(
    wallet_sessions, ledger_db
):
    from src.solana.wallets.analysis import AnalysisRefused

    await seed_default(wallet_sessions)
    batch = await prepared(wallet_sessions)  # synthetic items (is_fixture)
    chain, _ = scenario()
    clock = Clock()
    budget = await ledger(ledger_db, clock)
    await window(budget, "ENRICH_W1")
    port = EnrichPort(chain)
    real = en.EnrichmentPass(
        wallet_sessions,
        BudgetedPort(port, budget, approval_id="ENRICH_W1", clock=clock),
        batch_id=batch,
        source=en.REAL_SOURCE,
        ledger_id=budget.ledger_id,
        clock=clock,
        monotonic=clock.monotonic,
    )
    with pytest.raises(AnalysisRefused, match="FIXTURE_DATA_IN_REAL_MEMORY"):
        await real.run_items()
    assert port.calls == []
