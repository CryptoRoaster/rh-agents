"""Wallet funding analysis: decoder, history, incremental runs, cache, budget. Offline.

Every address, signature and transaction here is SYNTHETIC (sha256 of a label)
and served by a fixture port; no provider is called. `getTransaction` answers
use the node's `json` encoding exactly as `src.solana.transactions` reads it.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from src.solana.address import b58decode, b58encode
from src.solana.programs import SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM
from src.solana.providerbudget.ledger import BudgetRefused, Consumer, LedgerPlan, SharedBudget
from src.solana.wallets import graph
from src.solana.wallets import views as views_module
from src.solana.wallets.analysis import BudgetedPort, WalletAnalyzer
from src.solana.wallets.decoder import (
    SYSTEM_PROGRAM,
    DecodedTransaction,
    DecodeError,
    Movement,
    decode,
    wallet_edges,
)
from src.solana.wallets.graph import GraphLimits, common_counterparties, neighbourhood
from src.solana.wallets.history import (
    DEEP,
    LEAN_PILOT,
    AnalysisProfile,
    ApprovalCaps,
    Coverage,
    HistoryError,
    choose_transactions,
    effective_limits,
    hard_maximum,
    parse_page,
)
from src.solana.wallets.priority import build_queue, select_queue
from src.solana.wallets.rules import Finality, Verification, canonical_json
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    edges,
    evidence,
    incidents,
    provider_calls,
    reputation,
    tx_cache,
    wallet_signatures,
)
from src.solana.wallets.store import SourceSpec, ensure_source, set_evidence_status
from tests.solana.test_provider_budget import PERIOD, Clock, _approval
from tests.solana.test_provider_budget import T0 as LEDGER_T0
from tests.solana.test_wallet_intelligence import key, sig

T0 = LEDGER_T0
# Room for several analysis runs a day; the approval is the binding cap here.
PLAN = LedgerPlan(
    day_reserved_limit=5_000,
    month_reserved_limit=20_000,
    consumer_day_limits={"DISCOVERY": 1_000, "WALLET_INTEL": 4_000},
)
FIXTURE = SourceSpec(
    source_key="fixture:wallet-graph",
    kind="FIXTURE",
    label="SYNTHETIC wallet graph fixtures",
    fingerprint="0" * 64,
    provenance={"note": "synthetic"},
    is_fixture=True,
)
SMALL = AnalysisProfile(
    name="TEST_SMALL",
    enabled=True,
    max_primary_wallets=5,
    max_hops=1,
    max_signature_pages=1,
    page_size=3,
    max_transactions_per_wallet=10,
    max_funders_followed=1,
    max_funder_signature_pages=1,
    max_funder_transactions=5,
    max_duration_seconds=600,
    max_attempts_per_wallet=2,
)

TWO_PAGES = AnalysisProfile(**{**SMALL.__dict__, "max_signature_pages": 2})


# --- building node answers ----------------------------------------------------------


def system_transfer(lamports: int) -> str:
    return b58encode((2).to_bytes(4, "little") + lamports.to_bytes(8, "little"))


def create_account(lamports: int, owner: str, space: int = 165) -> str:
    return b58encode(
        (0).to_bytes(4, "little")
        + lamports.to_bytes(8, "little")
        + space.to_bytes(8, "little")
        + b58decode(owner)
    )


def token_transfer(amount: int) -> str:
    return b58encode(bytes([3]) + amount.to_bytes(8, "little"))


def token_transfer_checked(amount: int, decimals: int = 6) -> str:
    return b58encode(bytes([12]) + amount.to_bytes(8, "little") + bytes([decimals]))


def ix(
    keys: Sequence[str], program: str, accounts: Sequence[str], data: str, **extra: Any
) -> dict[str, Any]:
    return {
        "programIdIndex": keys.index(program),
        "accounts": [keys.index(item) for item in accounts],
        "data": data,
        **extra,
    }


def tx(
    label: str,
    keys: Sequence[str],
    instructions: Sequence[Mapping[str, Any]],
    *,
    signers: int = 1,
    slot: int = 100,
    at: datetime = T0,
    pre: Sequence[int] | None = None,
    inner: Sequence[Mapping[str, Any]] = (),
    token_balances: Sequence[Mapping[str, Any]] = (),
    err: Any = None,
    version: Any = "legacy",
    loaded: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    total = len(keys) + sum(len(item) for item in (loaded or {}).values())
    balances = list(pre) if pre is not None else [10_000_000_000] * total
    return {
        "slot": slot,
        "blockTime": int(at.timestamp()),
        "version": version,
        "meta": {
            "err": err,
            "fee": 5000,
            "preBalances": balances,
            "postBalances": balances,
            "innerInstructions": list(inner),
            "loadedAddresses": dict(loaded or {"writable": [], "readonly": []}),
            "preTokenBalances": [],
            "postTokenBalances": list(token_balances),
            "logMessages": [],
        },
        "transaction": {
            "signatures": [sig(label)],
            "message": {
                "header": {"numRequiredSignatures": signers},
                "accountKeys": list(keys[: len(keys)]),
                "instructions": list(instructions),
            },
        },
    }


def funding(
    label: str, source: str, target: str, lamports: int, *, empty: bool = True, **kw: Any
) -> dict[str, Any]:
    keys = [source, target, SYSTEM_PROGRAM]
    return tx(
        label,
        keys,
        [ix(keys, SYSTEM_PROGRAM, [source, target], system_transfer(lamports))],
        pre=[10_000_000_000, 0 if empty else 5, 1],
        **kw,
    )


def entry(label: str, slot: int, *, failed: bool = False) -> dict[str, Any]:
    return {
        "signature": sig(label),
        "slot": slot,
        "blockTime": int((T0 + timedelta(seconds=slot)).timestamp()),
        "err": {"InstructionError": [0, "Custom"]} if failed else None,
        "confirmationStatus": "finalized",
    }


class FixturePort:
    """Serves synthetic histories newest first, like getSignaturesForAddress."""

    def __init__(
        self,
        histories: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        transactions: Mapping[str, Mapping[str, Any]] | None = None,
        accounts: Mapping[str, Mapping[str, Any]] | None = None,
        failing: frozenset[str] = frozenset(),
        consistent_slots: bool = True,
    ) -> None:
        self.histories = {k: list(v) for k, v in (histories or {}).items()}
        self.transactions = dict(transactions or {})
        # A node answers a transaction at the slot its listing named; the
        # synthetic builders default to slot 100, so the listing's slot is
        # served (consistent_slots=False keeps a contradiction on purpose).
        self.consistent_slots = consistent_slots
        self.accounts = dict(accounts or {})
        self.failing = failing
        self.calls: list[tuple[Any, ...]] = []
        self.commitments: set[str] = set()

    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object:
        self.calls.append(("signatures", address, before, until, limit))
        if address in self.failing:
            raise RuntimeError("synthetic provider failure")
        items = self.histories.get(address, [])
        start = 0
        if before is not None:
            start = next(i for i, item in enumerate(items) if item["signature"] == before) + 1
        page: list[Mapping[str, Any]] = []
        for item in items[start:]:
            if until is not None and item["signature"] == until:
                break
            page.append(item)
            if len(page) == limit:
                break
        return page

    async def transaction(self, signature: str, *, commitment: str) -> Mapping[str, Any] | None:
        assert commitment in ("confirmed", "finalized")
        self.commitments.add(commitment)
        self.calls.append(("transaction", signature))
        found = self.transactions.get(signature)
        if found is None or not self.consistent_slots:
            return found
        listed = next(
            (
                item["slot"]
                for items in self.histories.values()
                for item in items
                if item["signature"] == signature
            ),
            None,
        )
        return found if listed is None else {**found, "slot": listed}

    async def multiple_accounts(self, addresses: Sequence[str]) -> Sequence[object]:
        self.calls.append(("accounts", tuple(addresses)))
        return [
            self.accounts.get(item, {"owner": SYSTEM_PROGRAM, "executable": False})
            for item in addresses
        ]

    def count(self, kind: str) -> int:
        return sum(1 for item in self.calls if item[0] == kind)


async def _budget(
    ledger_db: Callable[[], Any], clock: Clock, approval_id: str = "FIXTURE_APPROVAL", **caps: Any
) -> SharedBudget:
    from src.solana.providerbudget.ledger import init_ledger

    sessions = await ledger_db()
    ledger_id = await init_ledger(
        sessions, label="test", now=clock(), plan=PLAN, periods=[PERIOD], statements=[]
    )
    budget = SharedBudget(sessions, ledger_id=ledger_id, clock_source=clock)
    values = {"wallet_limit": 50, "request_limit": 500, "credit_limit": 40}
    values.update(caps)
    await budget.issue(_approval(approval_id, **values))
    await budget.activate(approval_id, actor="test")
    return budget


def _analyzer(
    wallet_sessions: Any,
    budget: SharedBudget,
    port: FixturePort,
    clock: Clock,
    *,
    profile: AnalysisProfile = SMALL,
    approval_id: str = "FIXTURE_APPROVAL",
    **extra: Any,
) -> WalletAnalyzer:
    return WalletAnalyzer(
        wallet_sessions,
        BudgetedPort(port, budget, approval_id=approval_id, clock=clock),
        profile=profile,
        source=FIXTURE,
        ledger_id=budget.ledger_id,
        clock=clock,
        **extra,
    )


async def _rows(sessions: Any, table: Any, *where: Any) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(select(table).where(*where))).all())


async def _checkpoint(sessions: Any, address: str) -> Any:
    return (await _rows(sessions, analysis_checkpoints, analysis_checkpoints.c.address == address))[
        0
    ]


def _decode(raw: Mapping[str, Any], finality: str = "FINALIZED") -> DecodedTransaction:
    return decode(raw, finality=finality, received_at=T0, is_fixture=True)


# --- decoder ----------------------------------------------------------------------------


def test_a_sol_transfer_into_an_empty_account_is_proven_funding_and_nothing_more():
    funder, creator = key("dec-funder"), key("dec-creator")
    decoded = _decode(funding("dec-1", funder, creator, 2_000_000_000))
    (move,) = decoded.transfers
    assert (move.movement, move.source, move.target, move.amount_raw) == (
        Movement.SOL_TRANSFER,
        funder,
        creator,
        2_000_000_000,
    )
    assert move.target_was_empty is True and (move.outer_index, move.inner_index) == (0, None)
    found, _ = wallet_edges(decoded)
    assert [(item.relation, item.source, item.target) for item in found] == [
        ("FUNDING_PROVEN", funder, creator)
    ]
    topped_up, _ = wallet_edges(_decode(funding("dec-2", funder, creator, 5, empty=False)))
    assert [item.relation for item in topped_up] == ["SOL_TRANSFER"]


def test_rent_for_a_program_account_is_not_wallet_funding():
    payer, token_account = key("rent-payer"), key("rent-token-account")
    keys = [payer, token_account, SYSTEM_PROGRAM, SPL_TOKEN_PROGRAM]
    decoded = _decode(
        tx(
            "rent",
            keys,
            [
                ix(
                    keys,
                    SYSTEM_PROGRAM,
                    [payer, token_account],
                    create_account(2_039_280, SPL_TOKEN_PROGRAM),
                )
            ],
            signers=2,
        )
    )
    assert decoded.transfers[0].movement is Movement.ACCOUNT_CREATION
    found, skipped = wallet_edges(decoded)
    assert [item.relation for item in found] == ["FEE_PAYER"]  # payer paid for the 2nd signer
    assert skipped == ["PROGRAM_ACCOUNT_CREATION"]


def test_token_transfers_move_between_owners_only_as_the_transaction_states_them():
    alice, bob, mint = key("tok-alice"), key("tok-bob"), key("tok-mint")
    source, target = key("tok-ata-a"), key("tok-ata-b")
    keys = [alice, source, target, mint, SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM]
    balances = [
        {"accountIndex": 1, "mint": mint, "owner": alice},
        {"accountIndex": 2, "mint": mint, "owner": bob},
    ]
    plain = _decode(
        tx(
            "tok-1",
            keys,
            [ix(keys, SPL_TOKEN_PROGRAM, [source, target, alice], token_transfer(500))],
            token_balances=balances,
        )
    )
    (move,) = plain.transfers
    assert (move.source, move.target, move.asset, move.source_account) == (alice, bob, mint, source)
    assert [(e.relation, e.source, e.target, e.asset) for e in wallet_edges(plain)[0]] == [
        ("TOKEN_TRANSFER", alice, bob, mint)
    ]
    checked_2022 = _decode(
        tx(
            "tok-2",
            keys,
            [
                ix(
                    keys,
                    TOKEN_2022_PROGRAM,
                    [source, mint, target, alice],
                    token_transfer_checked(7),
                )
            ],
            token_balances=balances,
        )
    )
    assert checked_2022.transfers[0].program == "TOKEN_2022"
    unknown_owner = _decode(
        tx(
            "tok-3",
            keys,
            [ix(keys, SPL_TOKEN_PROGRAM, [source, target, alice], token_transfer(1))],
            token_balances=balances[:1],
        )
    )
    found, skipped = wallet_edges(unknown_owner)
    assert found == [] and skipped == ["TOKEN_ACCOUNT_OWNER_UNKNOWN"]
    assert unknown_owner.transfers[0].target is None  # the token account is not taken for a wallet
    fee_extension = _decode(
        tx(
            "tok-4",
            keys,
            [
                ix(
                    keys,
                    TOKEN_2022_PROGRAM,
                    [source, mint, target, alice],
                    b58encode(bytes([26, 1])),
                )
            ],
        )
    )
    assert fee_extension.transfers == () and fee_extension.unsupported == (
        "TOKEN_2022_TRANSFER_FEE_EXTENSION",
    )


def test_inner_instructions_keep_their_cpi_position():
    user, pool, router = key("cpi-user"), key("cpi-pool"), key("cpi-router")
    keys = [user, pool, router, SYSTEM_PROGRAM]
    decoded = _decode(
        tx(
            "cpi",
            keys,
            [ix(keys, router, [user, pool], "")],
            inner=[
                {
                    "index": 0,
                    "instructions": [
                        ix(keys, SYSTEM_PROGRAM, [user, pool], system_transfer(9), stackHeight=2)
                    ],
                }
            ],
        )
    )
    (move,) = decoded.transfers
    assert (move.outer_index, move.inner_index, move.stack_height) == (0, 0, 2)


def test_a_versioned_transaction_reads_lookup_table_addresses():
    payer, far = key("alt-payer"), key("alt-target")
    keys = [payer, SYSTEM_PROGRAM]
    raw = tx(
        "alt",
        keys,
        [{"programIdIndex": 1, "accounts": [0, 2], "data": system_transfer(77)}],
        version=0,
        loaded={"writable": [far], "readonly": []},
    )
    decoded = _decode(raw)
    assert decoded.version == "0" and decoded.lookup_table_addresses == 1
    assert decoded.transfers[0].target == far


def test_a_failed_transaction_moved_nothing():
    funder, creator = key("fail-funder"), key("fail-creator")
    decoded = _decode(
        funding("fail", funder, creator, 1_000, err={"InstructionError": [0, "Custom"]})
    )
    assert decoded.success is False and decoded.transfers == ()
    assert wallet_edges(decoded) == ([], ["FAILED_TRANSACTION"])


def test_a_fee_payer_is_not_a_funder():
    payer, signer = key("fee-payer"), key("fee-signer")
    keys = [payer, signer, SYSTEM_PROGRAM]
    decoded = _decode(tx("fee", keys, [], signers=2))
    found, _ = wallet_edges(decoded)
    assert [(item.relation, item.source, item.target, item.amount_raw) for item in found] == [
        ("FEE_PAYER", payer, signer, None)
    ]


def test_sol_wrapped_into_a_fresh_program_account_is_not_wallet_funding():
    # Wrapping SOL: a fresh on-curve keypair account is created for the token
    # program, then topped up in the same transaction. It is no wallet.
    payer, wrapped = key("wrap-payer"), key("wrap-account")
    keys = [payer, wrapped, SYSTEM_PROGRAM, SPL_TOKEN_PROGRAM]
    decoded = _decode(
        tx(
            "wrap",
            keys,
            [
                ix(
                    keys,
                    SYSTEM_PROGRAM,
                    [payer, wrapped],
                    create_account(2_039_280, SPL_TOKEN_PROGRAM),
                ),
                ix(keys, SYSTEM_PROGRAM, [payer, wrapped], system_transfer(1_000_000_000)),
            ],
            signers=2,
            pre=[10_000_000_000, 0, 1, 1],
        )
    )
    found, skipped = wallet_edges(decoded)
    assert [item.relation for item in found] == ["FEE_PAYER"]
    assert skipped == ["PROGRAM_ACCOUNT_CREATED_HERE", "PROGRAM_ACCOUNT_CREATION"]


def test_only_the_first_inflow_into_an_empty_account_is_its_funding():
    first, second, creator = key("two-first"), key("two-second"), key("two-creator")
    keys = [first, second, creator, SYSTEM_PROGRAM]
    decoded = _decode(
        tx(
            "two-inflows",
            keys,
            [
                ix(keys, SYSTEM_PROGRAM, [first, creator], system_transfer(1_000)),
                ix(keys, SYSTEM_PROGRAM, [second, creator], system_transfer(2_000)),
            ],
            signers=2,
            pre=[10_000_000_000, 10_000_000_000, 0, 1],
        )
    )
    found, _ = wallet_edges(decoded)
    assert [(item.relation, item.source) for item in found if item.relation != "FEE_PAYER"] == [
        ("FUNDING_PROVEN", first),
        ("SOL_TRANSFER", second),
    ]


def test_a_boolean_version_is_not_version_zero():
    funder, creator = key("bool-funder"), key("bool-creator")
    with pytest.raises(DecodeError):
        _decode(funding("bool-version", funder, creator, 1, version=False))


def test_weak_finality_and_malformed_answers_give_no_edges():
    funder, creator = key("weak-funder"), key("weak-creator")
    assert wallet_edges(_decode(funding("weak", funder, creator, 1), finality="PROCESSED")) == (
        [],
        ["FINALITY_TOO_WEAK"],
    )
    broken = funding("broken", funder, creator, 1)
    broken["meta"]["preBalances"] = [1]
    with pytest.raises(DecodeError):
        _decode(broken)
    cached = _decode(funding("cached", funder, creator, 1))
    assert DecodedTransaction.from_document(cached.document()) == cached


# --- history -----------------------------------------------------------------------------


def test_a_signature_page_is_bounded_newest_first_and_without_duplicates():
    assert [item.slot for item in parse_page([entry("p1", 9), entry("p2", 5)], limit=3)] == [9, 5]
    with pytest.raises(HistoryError, match="newest first"):
        parse_page([entry("p1", 5), entry("p2", 9)], limit=3)
    with pytest.raises(HistoryError, match="twice"):
        parse_page([entry("p1", 9), entry("p1", 9)], limit=3)
    with pytest.raises(HistoryError):
        parse_page([entry("p1", 9)] * 4, limit=3)
    listed = parse_page(
        [entry("c1", 9), entry("c2", 8, failed=True), entry("c3", 7), entry("c4", 1)], limit=4
    )
    assert choose_transactions(listed, 2) == [sig("c4"), sig("c1")]  # oldest, newest; never failed


def test_profiles_are_bounded_and_the_smallest_limit_binds():
    with pytest.raises(ValueError, match="not enabled"):
        effective_limits(
            DEEP, ApprovalCaps(10, 10, 10, 10), requested_wallets=1, budget_remaining=None
        )
    pilot = hard_maximum(LEAN_PILOT, 25)
    assert pilot == {
        "primaries": 25,
        "funders": 25,
        "wallets": 50,
        "requests": 25 * (1 + 10 + 1 + 1 + 5),
        "reserved_credits": 25 * (10 + 100 + 1 + 10 + 50),
    }
    assert pilot["reserved_credits"] <= 5_000
    plan = effective_limits(
        LEAN_PILOT,
        ApprovalCaps(
            wallet_limit=50, request_limit=2_000, credit_limit=5_000, max_duration_seconds=1_800
        ),
        requested_wallets=40,
        budget_remaining=3_000,
    )
    assert plan["primaries"] == 17 and plan["hard_maximum"]["reserved_credits"] <= 3_000
    assert plan["binding"] == "credits_or_requests"


# --- analysis ------------------------------------------------------------------------------


async def test_one_page_is_not_a_history_and_never_names_a_first_funder(wallet_sessions, ledger_db):
    clock = Clock()
    creator, funder = key("trunc-creator"), key("trunc-funder")
    history = [entry(f"trunc-{index}", 100 - index) for index in range(5)]  # 5 > one page of 3
    transactions = {
        item["signature"]: funding(
            f"trunc-{i}", funder, creator, 10 + i, empty=i == 4, slot=item["slot"]
        )
        for i, item in enumerate(history)
    }
    port = FixturePort({creator: history}, transactions)
    budget = await _budget(ledger_db, clock, credit_limit=200)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.coverage == Coverage.HISTORY_TRUNCATED.value and state.reached_start is False
    assert state.signatures_seen == 3 and report.results[0].transactions_fetched == 3
    funding_view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert funding_view["first_listed_funding"]["status"] == "UNKNOWN"
    assert "HISTORY_TRUNCATED" in " ".join(funding_view["unknown_reasons"])


async def test_a_wallet_grows_incrementally_and_old_work_is_not_repeated(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("inc-creator"), key("inc-funder")
    history = [entry(f"inc-{index}", 100 - index) for index in range(5)]
    transactions = {
        item["signature"]: funding(
            f"inc-{i}", funder, creator, 10 + i, empty=i == 4, slot=item["slot"]
        )
        for i, item in enumerate(history)
    }
    port = FixturePort({creator: history}, transactions)
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    clock.move(minutes=5)
    await budget.issue(_approval("FIXTURE_APPROVAL_2", credit_limit=400, request_limit=100))
    await budget.activate("FIXTURE_APPROVAL_2", actor="test")
    port.calls.clear()
    second = await _analyzer(
        wallet_sessions,
        budget,
        port,
        clock,
        approval_id="FIXTURE_APPROVAL_2",
        profile=TWO_PAGES,  # one for the newer check, one further back
    ).run([creator])
    assert port.calls[0] == ("signatures", creator, None, sig("inc-0"), 3)  # only newer ones
    assert port.calls[1][:3] == ("signatures", creator, sig("inc-2"))  # then further back
    assert port.count("transaction") == 2  # the three decoded before are not fetched again
    state = await _checkpoint(wallet_sessions, creator)
    assert state.reached_start is True and state.coverage == Coverage.HISTORY_COMPLETE.value
    assert second.results[0].transactions_fetched == 2
    funding_view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert funding_view["first_listed_funding"]["status"] == "EARLIEST_LISTED_FUNDING"
    assert funding_view["first_listed_funding"]["funder"] == funder


async def test_new_signatures_beyond_one_page_leave_a_known_gap(wallet_sessions, ledger_db):
    clock = Clock()
    creator = key("gap-creator")
    history = [entry("gap-old", 10)]
    port = FixturePort(
        {creator: history}, {sig("gap-old"): funding("gap-old", key("gap-f"), creator, 1, slot=10)}
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert (await _checkpoint(wallet_sessions, creator)).coverage == Coverage.HISTORY_COMPLETE.value
    port.histories[creator] = [entry(f"gap-new-{i}", 50 - i) for i in range(4)] + history
    await budget.issue(_approval("FIXTURE_APPROVAL_2", credit_limit=400, request_limit=100))
    await budget.activate("FIXTURE_APPROVAL_2", actor="test")
    await _analyzer(
        wallet_sessions,
        budget,
        port,
        clock,
        approval_id="FIXTURE_APPROVAL_2",
        profile=AnalysisProfile(**{**SMALL.__dict__, "max_transactions_per_wallet": 0}),
    ).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.gaps == [{"before": sig("gap-new-2"), "until": sig("gap-old")}]
    assert state.coverage == Coverage.HISTORY_PARTIAL.value


async def test_one_transaction_is_fetched_once_for_every_wallet_in_it(
    wallet_sessions, ledger_db, monkeypatch
):
    clock = Clock()
    funder, first, second = key("cache-funder"), key("cache-a"), key("cache-b")
    keys = [funder, first, second, SYSTEM_PROGRAM]
    shared = tx(
        "cache-shared",
        keys,
        [
            ix(keys, SYSTEM_PROGRAM, [funder, first], system_transfer(5)),
            ix(keys, SYSTEM_PROGRAM, [funder, second], system_transfer(6)),
        ],
        pre=[10_000, 0, 0, 1],
    )
    listing = [entry("cache-shared", 50)]
    port = FixturePort({first: listing, second: listing, funder: []}, {sig("cache-shared"): shared})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([first, second])
    assert port.count("transaction") == 1
    hits = {item.address: item.cache_hits for item in report.results}
    assert hits[second] == 1
    assert len(await _rows(wallet_sessions, tx_cache)) == 1
    # The graph's time bounds (1 s setup, 2 s work; tested in
    # test_wallet_graph_bounds) answered "unread" on a loaded CI runner (main
    # push run 49563153307: `common == []`). This test is about the relation,
    # so it reads without them; the assertion is unchanged.
    relaxed = GraphLimits(timeout_seconds=30.0, setup_seconds=30.0)
    monkeypatch.setattr(graph, "HARD_LIMITS", relaxed)
    common = await common_counterparties(
        wallet_sessions, [first, second], role="funders", limits=relaxed
    )
    assert common["truncation_reasons"] == []
    assert common["common"] == [funder]  # a shared funder: a relation, not common control


async def test_a_restart_continues_from_the_checkpoint(wallet_sessions, ledger_db):
    clock = Clock()
    creator, funder = key("restart-creator"), key("restart-funder")
    history = [entry("restart-1", 20), entry("restart-0", 10)]
    port = FixturePort(
        {creator: history},
        {sig("restart-0"): funding("restart-0", funder, creator, 3, slot=10)},  # restart-1 missing
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.pending_transactions == 1 and state.coverage == Coverage.HISTORY_PARTIAL.value
    port.transactions[sig("restart-1")] = funding(
        "restart-1", funder, creator, 4, empty=False, slot=20
    )
    port.calls.clear()
    await budget.issue(_approval("FIXTURE_APPROVAL_2", credit_limit=400, request_limit=100))
    await budget.activate("FIXTURE_APPROVAL_2", actor="test")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id="FIXTURE_APPROVAL_2").run(
        [creator]
    )
    assert ("transaction", sig("restart-0")) not in port.calls
    assert ("transaction", sig("restart-1")) in port.calls
    assert (await _checkpoint(wallet_sessions, creator)).coverage == Coverage.HISTORY_COMPLETE.value
    async with wallet_sessions() as session:
        listed = (
            await session.execute(
                select(func.count())
                .select_from(wallet_signatures)
                .where(wallet_signatures.c.address == creator)
            )
        ).scalar_one()
    assert listed == 2  # listed twice across runs, stored once


async def test_an_exhausted_budget_stops_cleanly_and_names_what_was_not_reached(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creators = [key(f"exhaust-{index}") for index in range(3)]
    port = FixturePort({item: [entry(f"exhaust-tx-{item}", 5)] for item in creators})
    for item in creators:
        port.transactions[sig(f"exhaust-tx-{item}")] = funding(
            f"exhaust-tx-{item}", key("exhaust-f"), item, 1, slot=5
        )
    budget = await _budget(ledger_db, clock, credit_limit=25, request_limit=100)
    batch, _ = await build_queue(wallet_sessions, now=clock(), limit=0, sample_size=0, seed="x")
    report = await _analyzer(wallet_sessions, budget, port, clock).run(creators, queue_batch=batch)
    assert report.stop_reason == "BUDGET:APPROVAL_EXHAUSTED"
    stopped = [item for item in report.results if item.budget_stopped]
    assert stopped and stopped[0].coverage == Coverage.ANALYSIS_BUDGET_EXHAUSTED.value
    assert report.not_reached  # reported, never silently dropped
    assert report.summary()["not_reached"] == len(report.not_reached)


async def test_an_approval_runs_once_per_memory_and_a_consumed_one_never(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator = key("once-creator")
    port = FixturePort({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    with pytest.raises(BudgetRefused, match="ALREADY_USED"):
        await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    # The run consumed the approval in the ledger itself: no other memory can
    # spend what is left of it, and it cannot be finished a second time.
    with pytest.raises(BudgetRefused, match="APPROVAL_CONSUMED"):
        await budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id="FIXTURE_APPROVAL",
            method="getTransaction",
            reserved=10,
            expected=1,
        )
    with pytest.raises(BudgetRefused, match="APPROVAL_NOT_FINISHABLE"):
        await budget.finish("FIXTURE_APPROVAL", actor="test")


async def test_a_failing_provider_is_not_replaced_and_attempts_are_bounded(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator = key("down-creator")
    port = FixturePort(failing=frozenset({creator}))
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    first = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert first.results[0].error and port.count("signatures") == 1
    for index in (2, 3):
        await budget.issue(
            _approval(f"FIXTURE_APPROVAL_{index}", credit_limit=400, request_limit=100)
        )
        await budget.activate(f"FIXTURE_APPROVAL_{index}", actor="test")
        await _analyzer(
            wallet_sessions, budget, port, clock, approval_id=f"FIXTURE_APPROVAL_{index}"
        ).run([creator])
    assert port.count("signatures") == 2  # the third run does not ask again
    assert (
        await _checkpoint(wallet_sessions, creator)
    ).coverage == Coverage.HISTORY_UNAVAILABLE.value


async def test_one_funder_is_followed_one_hop_and_never_a_service_or_hub(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder, grand = key("hop-creator"), key("hop-funder"), key("hop-grand")
    port = FixturePort(
        {
            creator: [entry("hop-1", 20)],
            funder: [entry("hop-0", 10)],
            grand: [entry("hop-g", 5)],
        },
        {
            sig("hop-1"): funding("hop-1", funder, creator, 7, slot=20),
            sig("hop-0"): funding("hop-0", grand, funder, 9, slot=10),
            sig("hop-g"): funding("hop-g", key("hop-ggrand"), grand, 1, slot=5),
        },
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert [(item.address, item.hop) for item in report.results] == [(creator, 0), (funder, 1)]
    assert all(call[1] != grand for call in port.calls if call[0] == "signatures")  # no recursion
    around = await neighbourhood(wallet_sessions, creator, depth=2)
    assert {item["address"] for item in around["nodes"]} == {creator, funder, grand}


async def test_analysis_never_labels_a_rug_or_a_risk(wallet_sessions, ledger_db):
    clock = Clock()
    creator = key("norug-creator")
    port = FixturePort(
        {creator: [entry("norug", 5)]},
        {sig("norug"): funding("norug", key("norug-f"), creator, 1, slot=5)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert await _rows(wallet_sessions, incidents) == []
    assert await _rows(wallet_sessions, reputation) == []
    assert all(row.is_fixture for row in await _rows(wallet_sessions, edges))


async def test_contradicted_transaction_evidence_withdraws_the_funding(wallet_sessions, ledger_db):
    clock = Clock()
    creator, funder = key("contra-creator"), key("contra-funder")
    port = FixturePort(
        {creator: [entry("contra", 5)]},
        {sig("contra"): funding("contra", funder, creator, 1, slot=5)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    views = views_module.WalletViews(wallet_sessions)
    before = await views.funding(creator)
    assert before["incoming"] and before["incoming"][0]["source"] == funder
    (proof,) = await _rows(wallet_sessions, evidence, evidence.c.signature == sig("contra"))
    async with wallet_sessions() as session, session.begin():
        await set_evidence_status(
            session,
            proof.id,
            Verification.CONTRADICTED,
            reason="SYNTHETIC",
            actor="test",
            at=clock() + timedelta(minutes=1),
        )
    after = await views.funding(creator)
    assert after["incoming"] == [] and after["withdrawn_edges"] == 1
    assert after["first_listed_funding"]["status"] == "FIRST_TRANSACTION_EVIDENCE_WITHDRAWN"
    then = await views.funding(creator, as_of=clock() - timedelta(minutes=1))
    assert then["incoming"] == [] and then["checkpoint"] is None  # nothing was known then


async def test_the_run_has_a_time_limit(wallet_sessions, ledger_db):
    clock = Clock()
    creators = [key("time-a"), key("time-b")]
    port = FixturePort({item: [] for item in creators})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    ticks = iter([0.0, 10_000.0])  # the deadline is set at 0; the first check is late
    analyzer = _analyzer(
        wallet_sessions, budget, port, clock, monotonic=lambda: next(ticks, 10_000.0)
    )
    report = await analyzer.run(creators)
    assert report.stop_reason == "TIME_LIMIT" and report.not_reached == [creators[1]]


class SlowPort(FixturePort):
    """Each listing takes 40 s of (test) time."""

    def __init__(self, clock: Clock, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.clock = clock

    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object:
        self.clock.move(seconds=40)
        return await super().signatures(address, before=before, until=until, limit=limit)


@pytest.mark.parametrize(("ends_in", "reached"), [(60, 2), (3 * 86_400, 3)])
async def test_the_deadline_is_the_run_limit_or_the_approval_end_whichever_is_first(
    wallet_sessions, ledger_db, ends_in, reached
):
    clock = Clock()
    creators = [key("deadline-a"), key("deadline-b"), key("deadline-c")]
    port = SlowPort(clock, {item: [] for item in creators})
    budget = await _budget(
        ledger_db,
        clock,
        credit_limit=400,
        request_limit=100,
        ends_at=T0 + timedelta(seconds=ends_in),
    )
    analyzer = _analyzer(wallet_sessions, budget, port, clock, monotonic=clock.monotonic)
    report = await analyzer.run(creators)
    assert len(port.calls) == reached  # nothing is sent past the deadline
    interrupted = [item.address for item in report.results if item.interrupted == "TIME_LIMIT"]
    if reached < 3:
        assert report.stop_reason == "TIME_LIMIT" and interrupted == creators[reached:]
    else:
        assert report.stop_reason is None and interrupted == []
    # Fixed at the start from the monotonic clock: min(run limit 600 s, approval end).
    assert analyzer._deadline == 1_000.0 + min(600, ends_in)


async def test_only_signing_keys_are_investigated(wallet_sessions, ledger_db):
    clock = Clock()
    pda = key("only-pda", on_curve=False)
    port = FixturePort()
    budget = await _budget(ledger_db, clock)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([pda])
    assert report.results[0].skipped_reason == "NOT_A_SIGNING_KEY:PDA" and port.calls == []


# --- queue ---------------------------------------------------------------------------------


def test_the_queue_has_reasons_and_an_unbiased_seeded_sample():
    from src.solana.wallets.priority import QueueEntry

    found = [
        QueueEntry(
            key(f"q-{index}"),
            priority=100 - index,
            reasons=("VERIFIED_CREATOR",),
            comparison_sample=False,
        )
        for index in range(10)
    ]
    chosen = select_queue(found, limit=3, sample_size=2, seed="pilot-1")
    assert [item.address for item in chosen[:3]] == [key("q-0"), key("q-1"), key("q-2")]
    sample = chosen[3:]
    assert all(item.comparison_sample and "COMPARISON_SAMPLE" in item.reasons for item in sample)
    assert select_queue(found, limit=3, sample_size=2, seed="pilot-1") == chosen  # deterministic
    assert {item.address for item in sample}.isdisjoint({item.address for item in chosen[:3]})


async def test_build_queue_ranks_verified_creators_without_using_launch_mode(wallet_sessions):
    from tests.solana.test_wallet_intelligence import _register

    plain = key("queue-plain")
    await _register(wallet_sessions, plain)
    batch, chosen = await build_queue(wallet_sessions, now=T0, limit=10, sample_size=2, seed="s")
    assert chosen == []  # a registered wallet that created nothing is not eligible
    assert await _rows(wallet_sessions, analysis_queue) == []
    assert batch is not None
    assert Finality.FINALIZED.value == "FINALIZED"


# --- API --------------------------------------------------------------------------------


async def test_the_analysis_api_is_read_only_bounded_and_marks_fixtures(
    live_sessions, wallet_sessions, ledger_db
):
    import httpx

    from src.solana.api import create_app

    clock = Clock()
    creator, funder = key("api-creator"), key("api-funder")
    port = FixturePort(
        {creator: [entry("api-1", 5)]},
        {sig("api-1"): funding("api-1", funder, creator, 9, slot=5)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    batch, _ = await build_queue(wallet_sessions, now=clock(), limit=5, sample_size=1, seed="api")
    await _analyzer(wallet_sessions, budget, port, clock).run([creator], queue_batch=batch)
    app = create_app(live_sessions, wallet_sessions=wallet_sessions)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            summary = (await client.get("/api/solana/wallets/analysis")).json()
            queue = await client.get("/api/solana/wallets/analysis/queue", params={"limit": 1})
            funding_view = (await client.get(f"/api/solana/wallets/{creator}/funding")).json()
            listed = (await client.get("/api/solana/wallets", params={"limit": 200})).json()
            refused = [
                await client.get("/api/solana/wallets/analysis/queue", params={"limit": 500}),
                await client.get("/api/solana/wallets/not-an-address/funding"),
                await client.get(
                    f"/api/solana/wallets/{creator}/funding",
                    params={"as_of": "2026-12-08T10:00:00"},
                ),
            ]
            writes = [
                await client.post("/api/solana/wallets/analysis"),
                await client.delete(f"/api/solana/wallets/{creator}/funding"),
            ]
    assert summary["funding_edges"] == {"real": 0, "fixture": 1}
    assert summary["analysed"] == 0 and summary["coverage"] == {}  # fixtures are not coverage
    assert summary["fixture"]["analysed"] == 2 and summary["transactions_fetched"] == 0
    # signatures + transaction of the creator, the funder's account check and signatures
    assert summary["provider_spend"]["fixture"]["requests"] == 4
    assert summary["provider_spend"]["fixture"]["reserved_credits"] == 10 + 10 + 1 + 10
    assert "real" not in summary["provider_spend"]
    assert summary["billed_credits"] == "UNKNOWN"
    assert [item["wallets_requested"] for item in summary["cost_model"]] == [10, 25, 50, 100]
    assert summary["budget_ledger"]["connected"] is False
    assert queue.status_code == 200 and queue.json()["limit"] == 1
    assert funding_view["incoming"][0]["is_fixture"] is True
    assert funding_view["first_listed_funding"]["status"] == "EARLIEST_LISTED_FUNDING"
    assert [item.status_code for item in refused] == [422, 422, 422]
    assert all(item.status_code == 405 for item in writes)
    # Every listed row carries its own checkpoint's coverage, or None without one.
    rows = {item["address"]: item for item in listed["items"]}
    assert rows[creator]["history_coverage"] == Coverage.HISTORY_COMPLETE.value
    assert rows[creator]["history_coverage_fixture"] is True
    for address, item in rows.items():
        points = await _rows(
            wallet_sessions, analysis_checkpoints, analysis_checkpoints.c.address == address
        )
        expected = points[0].coverage if points else None
        assert item["history_coverage"] == expected, address


def test_pilot_cost_model_separates_expectation_reservation_and_hard_maximum():
    from src.solana.wallets.costs import PilotAssumptions, pilot_projection, pilot_scenarios

    rows = {item["wallets_requested"]: item for item in pilot_scenarios()}
    pilot = rows[25]
    assert pilot["profile"] == "LEAN_PILOT" and pilot["hard_maximum"]["reserved_credits"] == 4_275
    assert pilot["hard_maximum"]["reserved_credits"] <= 5_000  # the pilot's credit cap
    assert (
        pilot["expected_credits"]["if_signatures_bill_1"]
        <= pilot["reserved_credits_expected"]
        <= pilot["hard_maximum"]["reserved_credits"]
    )
    assert pilot["fits_wallet_intel_day_share"] is True
    assert rows[50]["fits_wallet_intel_day_share"] is False  # needs two days, never more
    assert rows[10]["discovery_room_left_today"] == 13_000
    cached = pilot_projection(25, assume=PilotAssumptions(cache_hit_rate=0.5))
    assert cached["calls_expected"]["getTransaction"] < pilot["calls_expected"]["getTransaction"]
    assert cached["hard_maximum"] == pilot["hard_maximum"]  # a cache never raises a cap
    period = pilot["billing_period"]  # reserved and billed credits kept apart
    assert period["internal_reserved_cap"] == 600_000
    assert period["this_run_hard_maximum_reserved"] == 4_275
    assert period["other_reservations"].startswith("UNKNOWN")
    assert period["billed_left_before_run"] == 1_000_000 - 1_026
    assert "billing_period_reserved_left" not in pilot


# --- commands and isolation -------------------------------------------------------------


def test_budget_and_wallet_commands_refuse_without_their_databases(capsys):
    import asyncio

    from src.solana.providerbudget.cli import REFUSED as BUDGET_REFUSED
    from src.solana.providerbudget.cli import run as budget_run
    from src.solana.wallets.cli import REFUSED, run

    assert asyncio.run(budget_run(["status"], {})) == BUDGET_REFUSED
    sqlite = {"SOLANA_BUDGET_DATABASE_URL": "sqlite+aiosqlite:///solana_budget.db"}
    assert asyncio.run(budget_run(["status"], sqlite)) == BUDGET_REFUSED
    wrong_name = {"SOLANA_BUDGET_DATABASE_URL": "postgresql+asyncpg://u@h/solana_wallet_budget"}
    assert asyncio.run(budget_run(["migrate"], wrong_name)) == BUDGET_REFUSED
    with pytest.raises(SystemExit):  # init needs its explicit confirmation flag
        asyncio.run(budget_run(["init", "--label", "x"], {}))
    with pytest.raises(SystemExit):  # there is no command that issues an approval
        asyncio.run(budget_run(["issue"], {}))
    assert asyncio.run(run(["build-queue", "--limit", "5", "--seed", "s"], {})) == REFUSED
    assert asyncio.run(run(["funding", "not-an-address"], {})) == REFUSED
    assert asyncio.run(run(["pilot-cost-model"], {})) == 0
    assert "REFUSED" in capsys.readouterr().err


def test_the_analysis_modules_hold_no_provider_client_and_no_signing():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "src" / "solana"
    files = [
        root / "wallets" / name
        for name in ("analysis.py", "decoder.py", "history.py", "priority.py", "services.py")
    ] + sorted((root / "providerbudget").glob("*.py"))
    text_all = " ".join(path.read_text().lower() for path in files)
    for word in (
        "import httpx",
        "import websockets",
        "aiohttp",
        "helius-rpc.com",
        "api_key",
        "sign_transaction",
        "sendtransaction",
        "keypair(",
        "place_order",
    ):
        assert word not in text_all, word


async def test_a_batch_withdrawal_stays_within_the_evidence_bound(wallet_sessions, ledger_db):
    """Found by the offline proof: a hub transaction with 120 transfers."""
    clock = Clock()
    hub, creator = key("batch-hub"), key("batch-creator")
    targets = [creator] + [key(f"batch-target-{index}") for index in range(119)]
    keys = [hub, *targets, SYSTEM_PROGRAM]
    batch = tx(
        "batch",
        keys,
        [ix(keys, SYSTEM_PROGRAM, [hub, item], system_transfer(1_000)) for item in targets],
        pre=[10**12] + [0] * len(targets) + [1],
        slot=50,
    )
    port = FixturePort({creator: [entry("batch", 50)]}, {sig("batch"): batch})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert report.stop_reason is None and report.results[0].edges_added == 120
    parts = await _rows(wallet_sessions, evidence, evidence.c.signature == sig("batch"))
    assert len(parts) > 1  # one 3.5 KB row cannot state 120 movements
    by_id = {row.id: row for row in parts}
    for row in parts:
        content = row.content
        assert len(canonical_json(content).encode()) <= 3_500
        assert content["transfers_total"] == 120 and content["parts_total"] == len(parts)
        assert content["provider_answer_sha256"] and content["decoder_version"]
    assert sum(row.content["transfers_kept"] for row in parts) == 120
    # Every stored edge rests on the part that states its own movement in full.
    for edge in await _rows(wallet_sessions, edges, edges.c.signature == sig("batch")):
        stated = by_id[edge.evidence_id].content["transfers"]
        assert any(
            item["position"] == [edge.instruction_index, edge.inner_instruction_index]
            and item["target"] == edge.target_address
            and item["amount_raw"] == str(edge.amount_raw)
            for item in stated
        ), edge
    assert [call for call in port.calls if call[0] == "signatures"] == [
        ("signatures", creator, None, None, SMALL.page_size)
    ]  # the hub (fan-out above the hub bound) is never followed


async def test_an_unexpected_error_records_a_failed_run_and_is_raised(
    wallet_sessions, ledger_db, monkeypatch
):
    from src.solana.wallets.sql import analysis_runs

    clock = Clock()
    creator = key("boom-creator")
    port = FixturePort(
        {creator: [entry("boom", 5)]},
        {sig("boom"): funding("boom", key("boom-f"), creator, 1, slot=5)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    analyzer = _analyzer(wallet_sessions, budget, port, clock)

    async def broken(*_: object) -> int:
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(analyzer, "_apply", broken)
    with pytest.raises(RuntimeError, match="synthetic"):
        await analyzer.run([creator])
    (run,) = await _rows(wallet_sessions, analysis_runs)
    assert run.status == "FAILED" and run.stop_reason == "ERROR:RuntimeError"
    assert len(await _rows(wallet_sessions, provider_calls)) == 2  # every sent call kept


# --- review fixes (security and delta review of RH_SOLANA_WALLET_GRAPH_01) ---------------


async def _next_approval(budget: SharedBudget, approval_id: str) -> str:
    await budget.issue(_approval(approval_id, credit_limit=400, request_limit=100))
    await budget.activate(approval_id, actor="test")
    return approval_id


def test_a_token_account_changing_owner_stays_unresolved_and_breaks_nothing():
    alice, bob, carol, mint = key("chg-alice"), key("chg-bob"), key("chg-carol"), key("chg-mint")
    source, target = key("chg-ata-a"), key("chg-ata-b")
    keys = [alice, source, target, mint, SPL_TOKEN_PROGRAM]
    raw = tx(
        "chg",
        keys,
        [ix(keys, SPL_TOKEN_PROGRAM, [source, target, alice], token_transfer(5))],
        token_balances=[
            {"accountIndex": 1, "mint": mint, "owner": carol},  # owner after
            {"accountIndex": 2, "mint": mint, "owner": bob},
        ],
    )
    raw["meta"]["preTokenBalances"] = [{"accountIndex": 1, "mint": mint, "owner": alice}]
    decoded = _decode(raw)  # no DecodeError: one ambiguous account does not void the rest
    (move,) = decoded.transfers
    assert move.source is None and move.target == bob
    assert wallet_edges(decoded) == ([], ["TOKEN_ACCOUNT_OWNER_UNKNOWN"])


async def test_a_clean_pass_resets_the_attempts_and_a_later_failure_keeps_what_was_read(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("ar-creator"), key("ar-funder")
    port = FixturePort(
        {creator: [entry("ar-0", 10)]},
        {sig("ar-0"): funding("ar-0", funder, creator, 4, slot=10)},
        failing=frozenset({creator}),
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert (await _checkpoint(wallet_sessions, creator)).attempts == 1
    port.failing = frozenset()
    approval = await _next_approval(budget, "AR_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert (state.attempts, state.coverage) == (0, Coverage.HISTORY_COMPLETE.value)
    read_at = state.analysed_at
    port.failing = frozenset({creator})
    for name in ("AR_3", "AR_4"):
        clock.move(minutes=5)
        approval = await _next_approval(budget, name)
        await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.attempts == 2 and state.coverage == Coverage.HISTORY_COMPLETE.value
    assert state.analysed_at == read_at  # failed passes read nothing new
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["first_listed_funding"]["status"] == "EARLIEST_LISTED_FUNDING"
    assert any(reason.startswith("LAST_READ_FAILED") for reason in view["unknown_reasons"])


async def test_an_undecodable_transaction_is_set_aside_without_blocking_the_wallet(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("ud-creator"), key("ud-funder")
    broken = funding("ud-1", funder, creator, 9, slot=20, empty=False)
    broken["meta"]["preBalances"] = [1]  # one balance for three accounts: not decodable
    port = FixturePort(
        {creator: [entry("ud-1", 20), entry("ud-0", 10)]},
        {sig("ud-0"): funding("ud-0", funder, creator, 4, slot=10), sig("ud-1"): broken},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert port.commitments == {"finalized"}  # the analysis asks at its own finality
    assert report.results[0].undecodable == 1 and report.results[0].edges_added == 1
    state = await _checkpoint(wallet_sessions, creator)
    assert state.coverage == Coverage.HISTORY_PARTIAL.value and state.pending_transactions == 1
    (row,) = await _rows(
        wallet_sessions, wallet_signatures, wallet_signatures.c.signature == sig("ud-1")
    )
    assert row.processed_at is not None and "preBalances" in row.decode_error
    assert {item.signature for item in await _rows(wallet_sessions, tx_cache)} == {sig("ud-0")}
    port.calls.clear()
    approval = await _next_approval(budget, "UD_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    assert port.count("transaction") == 0  # never fetched again: no retry loop


async def test_the_first_transaction_within_one_slot_follows_the_listing(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder, other = key("ss-creator"), key("ss-funder"), key("ss-other")
    older, newer = sorted(["ss-x", "ss-y"], key=sig, reverse=True)  # signature order misleads
    keys = [creator, other, SYSTEM_PROGRAM]
    port = FixturePort(
        {creator: [entry(newer, 10), entry(older, 10)]},  # newest first, as the node lists
        {
            sig(older): funding(older, funder, creator, 4, slot=10),
            sig(newer): tx(
                newer,
                keys,
                [ix(keys, SYSTEM_PROGRAM, [creator, other], system_transfer(1))],
                slot=10,
            ),
        },
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["first_listed_funding"] == {
        "status": "EARLIEST_LISTED_FUNDING",
        "funder": funder,
        "signature": sig(older),
        "kind": "DEPOSIT_AT_ZERO_BALANCE",
    }
    assert view["original_funding"]["status"] == "NOT_VERIFIED"

    lone = key("ss-lone")
    listing = [entry("ss-p", 30), entry("ss-q", 30), entry("ss-r", 30, failed=True)]
    port.histories[lone] = listing
    for label in ("ss-p", "ss-q"):
        port.transactions[sig(label)] = funding(label, funder, lone, 2, slot=30)
    approval = await _next_approval(budget, "SS_2")
    await _analyzer(
        wallet_sessions, budget, port, clock, approval_id=approval, profile=TWO_PAGES
    ).run([lone])  # a full first page: the second, empty one reaches the start
    view = await views_module.WalletViews(wallet_sessions).funding(lone)
    assert view["first_listed_funding"]["status"] == "UNKNOWN"
    assert any(
        reason.startswith("FIRST_TRANSACTION_ORDER_UNKNOWN") for reason in view["unknown_reasons"]
    )


async def test_a_wallet_stopped_by_the_budget_is_not_marked_done_in_the_queue(
    wallet_sessions, ledger_db
):
    from uuid import uuid4

    clock = Clock()
    creators = [key(f"qs-{index}") for index in range(3)]
    port = FixturePort({item: [entry(f"qs-tx-{item}", 5)] for item in creators})
    for item in creators:
        port.transactions[sig(f"qs-tx-{item}")] = funding(
            f"qs-tx-{item}", key("qs-f"), item, 1, slot=5
        )
    batch = uuid4()
    async with wallet_sessions.begin() as session:
        for index, item in enumerate(creators):
            await session.execute(
                analysis_queue.insert().values(
                    id=uuid4(),
                    batch_id=batch,
                    chain="solana",
                    address=item,
                    priority=100 - index,
                    reasons=["NOT_ANALYSED"],
                    comparison_sample=False,
                    state="QUEUED",
                    enqueued_at=clock(),
                    updated_at=clock(),
                )
            )
    budget = await _budget(ledger_db, clock, credit_limit=15, request_limit=100)  # stops mid-wallet
    report = await _analyzer(wallet_sessions, budget, port, clock).run(creators, queue_batch=batch)
    stopped = {item.address for item in report.results if item.budget_stopped and item.hop == 0}
    assert stopped == {creators[0]}  # its page was read, its transaction was refused
    states = {
        row.address: (row.state, row.note) for row in await _rows(wallet_sessions, analysis_queue)
    }
    for address in stopped:
        assert states[address][0] == "STOPPED" and states[address][1].startswith("BUDGET:")
    for address in report.not_reached:
        assert states[address][0] == "QUEUED"
    assert [address for address, (state, _) in states.items() if state == "DONE"] == []


async def test_an_empty_history_is_asked_again(wallet_sessions, ledger_db):
    clock = Clock()
    creator, funder = key("empty-creator"), key("empty-funder")
    port = FixturePort({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert (state.coverage, state.newest_signature) == (Coverage.HISTORY_COMPLETE.value, None)
    port.histories[creator] = [entry("empty-later", 40)]
    port.transactions[sig("empty-later")] = funding("empty-later", funder, creator, 3, slot=40)
    port.calls.clear()
    approval = await _next_approval(budget, "EMPTY_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    assert port.calls[0] == ("signatures", creator, None, None, 3)
    state = await _checkpoint(wallet_sessions, creator)
    assert state.newest_signature == sig("empty-later") and state.reached_start is True
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["first_listed_funding"]["status"] == "EARLIEST_LISTED_FUNDING"


async def test_one_page_profiles_read_toward_the_start_before_newer_signatures(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator = key("back-creator")
    port = FixturePort({creator: [entry(f"back-{index}", 100 - index) for index in range(5)]})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    lean = AnalysisProfile(**{**SMALL.__dict__, "max_transactions_per_wallet": 0})
    await _analyzer(wallet_sessions, budget, port, clock, profile=lean).run([creator])
    port.histories[creator].insert(0, entry("back-new", 200))
    port.calls.clear()
    approval = await _next_approval(budget, "BACK_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval, profile=lean).run(
        [creator]
    )
    assert port.calls[0] == ("signatures", creator, sig("back-2"), None, 3)  # further back
    state = await _checkpoint(wallet_sessions, creator)
    assert state.reached_start is True and state.signatures_seen == 5


def test_known_gaps_are_bounded_by_merging_the_newest():
    from src.solana.wallets.analysis import MAX_GAPS, _add_gap

    state: dict[str, Any] = {"gaps": []}
    for index in range(MAX_GAPS + 3):
        _add_gap(state, {"before": f"b{index}", "until": f"u{index}"})
    assert len(state["gaps"]) == MAX_GAPS
    assert state["gaps"][0] == {"before": "b0", "until": "u0"}  # the oldest stay exact
    assert state["gaps"][-1] == {"before": f"b{MAX_GAPS + 2}", "until": f"u{MAX_GAPS - 1}"}


async def test_the_funder_account_check_is_booked_to_the_wallet(wallet_sessions, ledger_db):
    clock = Clock()
    creator, funder = key("book-creator"), key("book-funder")
    port = FixturePort(
        {creator: [entry("book-0", 10)], funder: []},
        {sig("book-0"): funding("book-0", funder, creator, 4, slot=10)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert (state.requests, state.credits_reserved) == (3, 21)  # page 10 + tx 10 + accounts 1
    calls = await _rows(wallet_sessions, provider_calls)
    per_wallet = sum(row.requests for row in await _rows(wallet_sessions, analysis_checkpoints))
    assert per_wallet == len(calls)  # every call is in some wallet's checkpoint


async def test_an_analysed_earliest_funder_keeps_its_place(wallet_sessions, ledger_db):
    clock = Clock()
    creator, first, later = key("place-creator"), key("place-first"), key("place-later")
    port = FixturePort(
        {creator: [entry("place-1", 20), entry("place-0", 10)], first: [], later: []},
        {
            sig("place-0"): funding("place-0", first, creator, 4, slot=10),
            sig("place-1"): funding("place-1", later, creator, 5, slot=20, empty=False),
        },
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([first, creator])
    assert [item.address for item in report.results] == [first, creator]  # `later` not followed


async def test_fixture_and_real_analyses_never_touch_each_others_wallets(
    wallet_sessions, ledger_db
):
    from src.solana.wallets.analysis import _fresh

    clock = Clock()
    real = key("mix-real")
    async with wallet_sessions.begin() as session:
        await session.execute(
            analysis_checkpoints.insert().values(**_fresh(real, "LEAN", 0, clock(), False))
        )
    port = FixturePort({real: [entry("mix-0", 10)]})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([real])
    assert report.results[0].skipped_reason == "FIXTURE_REAL_MISMATCH"
    assert port.calls == []
    assert (await _checkpoint(wallet_sessions, real)).is_fixture is False


async def test_one_approval_one_run_is_also_a_database_constraint(wallet_sessions):
    from uuid import uuid4

    from sqlalchemy.exc import IntegrityError

    from src.solana.wallets.sql import analysis_runs

    row = {
        "profile": "LEAN",
        "approval_id": "UNIQUE_APPROVAL",
        "started_at": T0,
        "status": "RUNNING",
        "summary": {},
        "is_fixture": True,
    }
    async with wallet_sessions.begin() as session:
        await session.execute(analysis_runs.insert().values(run_id=uuid4(), **row))
    with pytest.raises(IntegrityError):
        async with wallet_sessions.begin() as session:
            await session.execute(analysis_runs.insert().values(run_id=uuid4(), **row))


async def test_a_sent_request_stays_in_the_audit_when_settling_fails(
    wallet_sessions, ledger_db, monkeypatch
):
    from src.solana.wallets.sql import analysis_runs

    clock = Clock()
    creator = key("settle-creator")
    port = FixturePort({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)

    async def broken(*_: object, **__: object) -> str:
        raise RuntimeError("synthetic settle failure")

    monkeypatch.setattr(budget, "settle", broken)
    with pytest.raises(RuntimeError, match="settle"):
        await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    (run,) = await _rows(wallet_sessions, analysis_runs)
    assert run.status == "FAILED"
    (call,) = await _rows(wallet_sessions, provider_calls)
    assert call.method == "getSignaturesForAddress"


async def test_an_answer_for_another_signature_is_a_provider_fault_not_evidence(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("swap-creator"), key("swap-funder")
    port = FixturePort(
        {creator: [entry("swap-0", 10)]},
        {sig("swap-0"): funding("swap-other", funder, creator, 4, slot=10)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert "another signature" in (report.results[0].error or "")
    (row,) = await _rows(
        wallet_sessions, wallet_signatures, wallet_signatures.c.signature == sig("swap-0")
    )
    assert row.processed_at is None and row.decode_error is None  # asked again next time
    assert (
        await _rows(wallet_sessions, edges) == [] and await _rows(wallet_sessions, tx_cache) == []
    )
    port.transactions[sig("swap-0")] = funding("swap-0", funder, creator, 4, slot=10)
    approval = await _next_approval(budget, "SWAP_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["first_listed_funding"]["status"] == "EARLIEST_LISTED_FUNDING"


def test_a_program_accounts_first_payment_is_not_handed_to_a_later_sender():
    pda_vault, wallet, creator = key("pda-vault"), key("pda-wallet"), key("pda-creator")
    keys = [wallet, creator, pda_vault, SYSTEM_PROGRAM]
    decoded = _decode(
        tx(
            "pda-first",
            keys,
            [
                ix(keys, SYSTEM_PROGRAM, [pda_vault, creator], system_transfer(1)),
                ix(keys, SYSTEM_PROGRAM, [wallet, creator], system_transfer(2)),
            ],
            pre=[10_000_000_000, 0, 10_000_000_000, 1],
        )
    )
    found, _ = wallet_edges(decoded)
    # Whether or not the first payer's edge is kept, the later one is a plain transfer.
    assert [(item.relation, item.source) for item in found if item.source == wallet] == [
        ("SOL_TRANSFER", wallet)
    ]


def test_an_account_assigned_to_a_program_is_no_wallet():
    payer, fresh = key("assign-payer"), key("assign-fresh")
    keys = [payer, fresh, SYSTEM_PROGRAM, SPL_TOKEN_PROGRAM]
    assign = b58encode((1).to_bytes(4, "little") + b58decode(SPL_TOKEN_PROGRAM))
    decoded = _decode(
        tx(
            "assign",
            keys,
            [
                ix(keys, SYSTEM_PROGRAM, [payer, fresh], system_transfer(2_039_280)),
                ix(keys, SYSTEM_PROGRAM, [fresh], assign),
            ],
            signers=2,
            pre=[10_000_000_000, 0, 1, 1],
        )
    )
    found, skipped = wallet_edges(decoded)
    assert [item.relation for item in found] == ["FEE_PAYER"]
    assert "PROGRAM_ACCOUNT_CREATED_HERE" in skipped
    to_system = b58encode((1).to_bytes(4, "little") + b58decode(SYSTEM_PROGRAM))
    plain = _decode(
        tx(
            "assign-system",
            keys,
            [
                ix(keys, SYSTEM_PROGRAM, [payer, fresh], system_transfer(5)),
                ix(keys, SYSTEM_PROGRAM, [fresh], to_system),
            ],
            signers=2,
            pre=[10_000_000_000, 0, 1, 1],
        )
    )
    assert "FUNDING_PROVEN" in [item.relation for item in wallet_edges(plain)[0]]


async def test_with_one_page_known_gaps_are_filled_before_the_next_newer_check(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator = key("fill-creator")
    port = FixturePort({creator: [entry("fill-old", 10)]})
    lean = AnalysisProfile(**{**SMALL.__dict__, "max_transactions_per_wallet": 0})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock, profile=lean).run([creator])
    port.histories[creator] = [entry(f"fill-new-{i}", 50 - i) for i in range(5)] + [
        entry("fill-old", 10)
    ]
    for name in ("FILL_2", "FILL_3"):
        approval = await _next_approval(budget, name)
        await _analyzer(
            wallet_sessions, budget, port, clock, approval_id=approval, profile=lean
        ).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.gaps == [] and state.signatures_seen == 6  # the gap was read, not starved


async def test_a_pass_that_read_pages_before_failing_moves_the_read_time(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator = key("late-fail-creator")
    port = FixturePort(
        {creator: [entry("late-1", 20), entry("late-0", 10)]}
    )  # transactions missing: fetched, not found, stay pending
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    first = (await _checkpoint(wallet_sessions, creator)).analysed_at
    clock.move(minutes=10)
    port.histories[creator].insert(0, entry("late-2", 30))

    async def down(signature: str, *, commitment: str) -> None:
        raise RuntimeError("synthetic provider failure")

    port.transaction = down  # type: ignore[method-assign]
    approval = await _next_approval(budget, "LATE_2")
    await _analyzer(wallet_sessions, budget, port, clock, approval_id=approval).run([creator])
    state = await _checkpoint(wallet_sessions, creator)
    assert state.error and state.signatures_seen == 3

    def utc(value: datetime) -> datetime:  # SQLite returns naive UTC times
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    assert utc(state.analysed_at) > utc(first)  # the newer page was read in this pass


# --- live hardening ----------------------------------------------------------------


async def test_a_transaction_answered_at_another_slot_than_listed_is_no_evidence(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("slot-creator"), key("slot-funder")
    port = FixturePort(
        {creator: [entry("slot-fund", 50)]},
        {sig("slot-fund"): funding("slot-fund", funder, creator, 7, slot=100)},
        consistent_slots=False,  # the node contradicts its own listing
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert await _rows(wallet_sessions, edges) == []
    assert await _rows(wallet_sessions, tx_cache) == []
    assert report.results[0].coverage != Coverage.HISTORY_COMPLETE.value


async def test_a_zero_balance_after_a_withdrawal_is_a_deposit_not_the_origin(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, first, second, sink = key("zb-creator"), key("zb-a"), key("zb-b"), key("zb-sink")
    keys = [creator, sink, SYSTEM_PROGRAM]
    port = FixturePort(
        {creator: [entry("zb-3", 30), entry("zb-2", 20), entry("zb-1", 10)]},
        {
            sig("zb-1"): funding("zb-1", first, creator, 5, slot=10),
            sig("zb-2"): tx(
                "zb-2",
                keys,
                [ix(keys, SYSTEM_PROGRAM, [creator, sink], system_transfer(5))],
                slot=20,
            ),
            sig("zb-3"): funding("zb-3", second, creator, 9, slot=30),
        },
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock, profile=TWO_PAGES).run([creator])
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["zero_balance_deposits"] == 2  # two deposits into an empty wallet
    assert view["first_listed_funding"]["funder"] == first
    assert view["earliest_observed_inflow"]["source"] == first
    assert view["earliest_observed_inflow"]["basis"].startswith("EARLIEST_IN_MEMORY")
    assert view["original_funding"]["status"] == "NOT_VERIFIED"  # never claimed from RPC


async def test_a_failed_transaction_before_the_first_deposit_leaves_the_first_unknown(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creator, funder = key("fb-creator"), key("fb-funder")
    port = FixturePort(
        {creator: [entry("fb-fund", 20), entry("fb-failed", 10, failed=True)]},
        {sig("fb-fund"): funding("fb-fund", funder, creator, 5, slot=20)},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock, profile=TWO_PAGES).run([creator])
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["first_listed_funding"]["status"] == "UNKNOWN"
    assert any(item.startswith("FAILED_TRANSACTION_BEFORE") for item in view["unknown_reasons"])
    assert view["zero_balance_deposits"] == 1  # the deposit is still proven as a movement


async def test_the_address_limit_holds_primaries_and_funders_together(wallet_sessions, ledger_db):
    clock = Clock()
    creators = [key(f"al-c{index}") for index in range(3)]
    funders = [key(f"al-f{index}") for index in range(3)]
    histories: dict[str, list[dict[str, Any]]] = {}
    transactions: dict[str, Mapping[str, Any]] = {}
    for index, (creator, funder) in enumerate(zip(creators, funders, strict=True)):
        label = f"al-fund-{index}"
        histories[creator] = [entry(label, 10 + index)]
        histories[funder] = [entry(label, 10 + index)]
        transactions[sig(label)] = funding(label, funder, creator, 5, slot=10 + index)
    port = FixturePort(histories, transactions)
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    capped = AnalysisProfile(**{**TWO_PAGES.__dict__, "max_total_addresses": 3})
    report = await _analyzer(wallet_sessions, budget, port, clock, profile=capped).run(creators)
    seen = {item.address for item in report.results}
    assert len(seen) <= 3 and report.addresses_limit_hit >= 1
    assert {call[1] for call in port.calls if call[0] == "signatures"} <= seen
    assert report.summary()["distinct_addresses"] == len(seen)


async def test_a_real_run_refuses_a_memory_holding_synthetic_analysis_data(
    wallet_sessions, ledger_db
):
    from src.solana.wallets.analysis import AnalysisRefused

    clock = Clock()
    creator = key("rm-creator")
    port = FixturePort({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock).run([creator])  # a fixture run
    approval = await _next_approval(budget, "RM_2")
    real = SourceSpec(
        source_key="provider:test-real",
        kind="PROVIDER",
        label="a real source (test)",
        fingerprint="2" * 64,
        provenance={"test": True},
    )
    analyzer = WalletAnalyzer(
        wallet_sessions,
        BudgetedPort(port, budget, approval_id=approval, clock=clock),
        profile=SMALL,
        source=real,
        ledger_id=budget.ledger_id,
        clock=clock,
    )
    calls = len(port.calls)
    with pytest.raises(AnalysisRefused, match="FIXTURE_DATA_IN_REAL_MEMORY"):
        await analyzer.run([creator])
    assert len(port.calls) == calls  # refused before any request
    info = await budget.approval(approval)
    assert info is not None and info["state"] == "ACTIVE" and not info["claimed"]


async def test_every_request_is_audited_as_it_happens_even_if_the_process_dies(
    wallet_sessions, ledger_db
):
    clock = Clock()
    creators = [key("crash-a"), key("crash-b")]

    class Dying(FixturePort):
        async def signatures(
            self, address: str, *, before: str | None, until: str | None, limit: int
        ) -> object:
            if address == creators[1]:
                raise SystemExit("killed")
            return await super().signatures(address, before=before, until=until, limit=limit)

    port = Dying({item: [] for item in creators})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    with pytest.raises(SystemExit):
        await _analyzer(wallet_sessions, budget, port, clock).run(creators)
    audited = await _rows(wallet_sessions, provider_calls)
    # The request on the wire when the process died is in the audit, IN_FLIGHT.
    assert sorted((row.address, row.outcome) for row in audited) == sorted(
        [(creators[0], "OK"), (creators[1], "IN_FLIGHT")]
    )
    info = await budget.approval("FIXTURE_APPROVAL")
    assert info is not None and info["state"] == "ACTIVE" and info["claimed"]
    with pytest.raises(BudgetRefused, match="APPROVAL_ALREADY_CLAIMED"):
        await budget.claim("FIXTURE_APPROVAL", run_token="another-run", actor="test")


async def test_a_fixture_never_reads_or_replaces_a_real_cache_row_of_the_same_key(
    wallet_sessions, ledger_db
):
    """The cache key has no `is_fixture`: a collision is never silent and never mixes."""
    from src.solana.wallets.decoder import DECODER_VERSION

    clock = Clock()
    creator, funder = key("col-creator"), key("col-funder")
    raw = funding("col-fund", funder, creator, 5, slot=40)
    real = decode(raw, finality="FINALIZED", received_at=clock(), is_fixture=False)
    provider = SourceSpec(
        source_key="provider:test-real-cache",
        kind="PROVIDER",
        label="a real source (test)",
        fingerprint="3" * 64,
        provenance={"test": True},
    )
    async with wallet_sessions.begin() as session:
        await ensure_source(session, provider, clock())  # PostgreSQL enforces the source
        await session.execute(
            tx_cache.insert().values(
                chain="solana",
                signature=sig("col-fund"),
                finality="FINALIZED",
                decoder_version=DECODER_VERSION,
                slot=40,
                block_time=real.block_time,
                success=True,
                raw_sha256="r" * 64,
                decoded=real.document(),
                fetched_at=clock(),
                source_key=provider.source_key,
                is_fixture=False,
            )
        )
    port = FixturePort({creator: [entry("col-fund", 40)]}, {sig("col-fund"): raw})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert port.count("transaction") == 1  # fetched: the real row was not read
    assert report.cache_collisions == 1 and report.summary()["cache_collisions"] == 1
    rows = await _rows(wallet_sessions, tx_cache)
    assert [(row.is_fixture, row.raw_sha256) for row in rows] == [(False, "r" * 64)]
    assert all(row.is_fixture for row in await _rows(wallet_sessions, edges))


def test_every_evidence_part_with_its_totals_stays_within_the_bound():
    """Found in review: the totals were added after measuring (a few bytes over)."""
    from src.solana.wallets.analysis import EVIDENCE_BYTES, MAX_EVIDENCE_PARTS, _evidence_parts

    hub = key("bound-hub")
    for count in range(1, 140, 3):
        targets = [key(f"bound-target-{count}-{index}") for index in range(count)]
        keys = [hub, *targets, SYSTEM_PROGRAM]
        raw = tx(
            f"bound-{count}",
            keys,
            [
                ix(keys, SYSTEM_PROGRAM, [hub, item], system_transfer(10**15 + index))
                for index, item in enumerate(targets)
            ],
            pre=[10**18] + [0] * count + [1],
            slot=50,
        )
        decoded = decode(raw, finality="FINALIZED", received_at=T0, is_fixture=True)
        parts = _evidence_parts(decoded, [sig(f"skip-{n}") for n in range(12)], "a" * 64)
        assert len(parts) <= MAX_EVIDENCE_PARTS
        for content in parts:
            assert len(canonical_json(content).encode()) <= EVIDENCE_BYTES, count
            assert content["parts_total"] == len(parts)


async def test_a_failing_stop_check_after_reserving_releases_the_reservation(
    wallet_sessions, ledger_db
):
    """Found in review: an error between reserving and sending must not leave it RESERVED."""
    from src.solana.providerbudget.sql import reservations

    clock = Clock()
    creator = key("closed-raises")

    class Counting(FixturePort):
        attempts = 0  # a port that counts its HTTP attempts (none happen here)

    port = Counting({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    budgeted = BudgetedPort(port, budget, approval_id="FIXTURE_APPROVAL", clock=clock)
    await budget.claim("FIXTURE_APPROVAL", run_token="closed-run-token", actor="test")
    budgeted.claim = "closed-run-token"
    checks = iter([None])

    def closed() -> str | None:
        value = next(checks, "raise")
        if value == "raise":
            raise RuntimeError("ps failed")
        return value

    budgeted.closed = closed
    with pytest.raises(Exception, match="failed"):
        await budgeted.signatures(creator, before=None, until=None, limit=10)
    assert port.calls == []
    async with budget.sessions() as session:
        states = [row.state for row in (await session.execute(select(reservations))).all()]
    assert states == ["RELEASED"]


async def test_an_inflow_without_block_time_is_never_taken_for_the_earliest(
    wallet_sessions, ledger_db
):
    """Found in review: a missing blockTime sorted first."""
    clock = Clock()
    creator, early, late = key("bt-creator"), key("bt-early"), key("bt-late")
    undated = funding("bt-late", late, creator, 3, slot=90, empty=False)
    undated["blockTime"] = None
    port = FixturePort(
        {creator: [entry("bt-late", 90), entry("bt-early", 10)]},
        {sig("bt-early"): funding("bt-early", early, creator, 5, slot=10), sig("bt-late"): undated},
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock, profile=TWO_PAGES).run([creator])
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["earliest_observed_inflow"]["source"] == early
    assert [item["slot"] for item in view["timeline"]] == [10, 90]


async def test_an_audit_that_cannot_be_written_stops_the_run_with_one_record(
    wallet_sessions, ledger_db
):
    """Found in review: a failed IN_FLIGHT write left two records for one reservation."""
    from src.solana.providerbudget.sql import reservations
    from src.solana.wallets.analysis import RunStop

    clock = Clock()
    creator = key("audit-down")

    class Counting(FixturePort):
        attempts = 0

    port = Counting({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    budgeted = BudgetedPort(port, budget, approval_id="FIXTURE_APPROVAL", clock=clock)
    await budget.claim("FIXTURE_APPROVAL", run_token="audit-run-token", actor="test")
    budgeted.claim = "audit-run-token"

    async def broken_sink(record: Any) -> None:
        raise RuntimeError("wallet database gone")

    budgeted.sink = broken_sink
    with pytest.raises(RunStop) as stopped:
        await budgeted.signatures(creator, before=None, until=None, limit=10)
    assert stopped.value.reason == "AUDIT_UNAVAILABLE"
    assert port.calls == []  # nothing sent without its audit row
    assert [(call.outcome, call.persisted) for call in budgeted.calls] == [
        ("NOT_SENT:AUDIT_UNAVAILABLE", False)
    ]
    async with budget.sessions() as session:
        states = [row.state for row in (await session.execute(select(reservations))).all()]
    assert states == ["RELEASED"]


async def test_the_detail_cap_never_cuts_the_earliest_inflow_without_block_time(
    wallet_sessions, ledger_db, monkeypatch
):
    """Found in review: SQL ordered by time (NULL last), the view by slot."""
    clock = Clock()
    creator, early = key("cap-creator"), key("cap-early")
    late, later = key("cap-late"), key("cap-later")
    undated = funding("cap-early", early, creator, 5, slot=10)
    undated["blockTime"] = None
    port = FixturePort(
        {creator: [entry("cap-later", 95), entry("cap-late", 90), entry("cap-early", 10)]},
        {
            sig("cap-early"): undated,
            sig("cap-late"): funding("cap-late", late, creator, 3, slot=90, empty=False),
            sig("cap-later"): funding("cap-later", later, creator, 2, slot=95, empty=False),
        },
    )
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    await _analyzer(wallet_sessions, budget, port, clock, profile=TWO_PAGES).run([creator])
    monkeypatch.setattr(views_module, "DETAIL_CAP", 1)  # the query reads 2 of 3 inflows
    view = await views_module.WalletViews(wallet_sessions).funding(creator)
    assert view["earliest_observed_inflow"]["source"] == early


async def test_a_long_halt_reason_fits_the_audit_and_the_run_closes_stopped(
    wallet_sessions, ledger_db
):
    """Found in review: `NOT_SENT:TRANSPORT_GUARD:UnbudgetedAttempt` exceeded the
    40-character outcome column (PostgreSQL refused it, the run stayed RUNNING)."""
    from src.solana.wallets.analysis import AUDIT_OUTCOME_CHARS, ProviderHalt
    from src.solana.wallets.sql import analysis_runs, provider_calls

    clock = Clock()
    creator = key("long-halt")

    class Guarded(FixturePort):
        attempts = 0  # the guard refuses before any attempt is counted

        async def signatures(self, *args: Any, **kwargs: Any) -> Any:
            raise ProviderHalt("TRANSPORT_GUARD:UnbudgetedAttempt")

    port = Guarded({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    report = await _analyzer(wallet_sessions, budget, port, clock).run([creator])
    assert report.stop_reason == "TRANSPORT_GUARD:UnbudgetedAttempt"
    audited = await _rows(wallet_sessions, provider_calls)
    assert [row.outcome for row in audited] == [
        "NOT_SENT:TRANSPORT_GUARD:UnbudgetedAttempt"[:AUDIT_OUTCOME_CHARS]
    ]
    (run,) = await _rows(wallet_sessions, analysis_runs)
    assert run.status == "STOPPED"


async def test_an_audit_row_written_twice_stays_one_row_with_the_last_outcome(
    wallet_sessions, ledger_db
):
    """Found in review: a row committed but not acknowledged was inserted again
    (primary key conflict: the run's close failed and the run stayed RUNNING)."""
    from src.solana.wallets.sql import analysis_runs, provider_calls

    clock = Clock()
    creator = key("twice")

    class Counting(FixturePort):
        attempts = 0  # counts HTTP attempts: an unsent request is provably unsent

    port = Counting({creator: []})
    budget = await _budget(ledger_db, clock, credit_limit=400, request_limit=100)
    analyzer = _analyzer(wallet_sessions, budget, port, clock)
    original = analyzer._audit

    async def committed_but_unacknowledged(record: Any) -> None:
        await original(record)  # the row is committed ...
        raise ConnectionError("... but the acknowledgement is lost")

    analyzer._audit = committed_but_unacknowledged  # type: ignore[method-assign]
    report = await analyzer.run([creator])
    assert report.stop_reason == "AUDIT_UNAVAILABLE"
    assert port.calls == []  # the request was never sent
    rows = await _rows(wallet_sessions, provider_calls)
    assert [row.outcome for row in rows] == ["NOT_SENT:AUDIT_UNAVAILABLE"]
    (run,) = await _rows(wallet_sessions, analysis_runs)
    assert run.status == "STOPPED"


def test_the_audit_bounds_equal_their_columns():
    from src.solana.wallets.analysis import AUDIT_OUTCOME_CHARS, STOP_REASON_CHARS
    from src.solana.wallets.sql import analysis_runs, provider_calls

    assert provider_calls.c.outcome.type.length == AUDIT_OUTCOME_CHARS
    assert analysis_runs.c.stop_reason.type.length == STOP_REASON_CHARS
