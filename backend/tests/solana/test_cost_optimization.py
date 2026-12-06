"""RH_SOLANA_DISCOVERY_COST_OPTIMIZATION_01: free discovery, selective enrichment, budgets.

No test opens a network connection: PumpPortal and Helius are the labelled
synthetic ports of `src.solana.live.pumpportal_fixture`.
"""

import asyncio
import base64
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.solana.accounts import (
    BONDING_CURVE_DISCRIMINATOR,
    AccountLayoutError,
    decode_bonding_curve,
    decode_mint,
    decode_token_account,
    is_bonding_curve_of,
)
from src.solana.address import b58encode
from src.solana.discovery import pumpfun
from src.solana.discovery.models import CurveKind, EvidenceBasis, LaunchPhase
from src.solana.discovery.sql import account_snapshots, provider_budgets, provider_claims
from src.solana.discovery.store import LaunchRecord
from src.solana.live.budget import BudgetExhausted
from src.solana.live.claims import ClaimSink, launch_from_claim
from src.solana.live.combined import CombinedConfig, CombinedMode, CombinedObserver
from src.solana.live.costs import (
    HELIUS_PLAN,
    PLANS,
    PeriodLimits,
    Provider,
    ProviderPlan,
    UnknownMethodCost,
    helius_credits,
    helius_ws_credits,
    reserve_holds,
)
from src.solana.live.enrichment import (
    Candidate,
    EnrichmentCaps,
    _creates_launch,
    holder_facts,
    plan,
    sampled,
)
from src.solana.live.fixture import signature as fixture_signature
from src.solana.live.ledger import LimitsChanged, ProviderLedger, Spend, ledger_rows
from src.solana.live.pumpportal import (
    ALLOWED_METHODS,
    PAID_METHODS,
    PUMPPORTAL_URL,
    ClaimKind,
    ForbiddenSubscription,
    GuardedConnection,
    checked_url,
    parse_message,
    subscription_message,
)
from src.solana.live.pumpportal_fixture import (
    CUSTOM_QUOTE,
    HeliusFixturePort,
    PumpPortalFixturePort,
    build_scenario,
    curve_account,
    mint_account,
    new_token_message,
)
from src.solana.live.views import Views
from src.solana.outcomes import (
    CurveSample,
    OutcomeStatus,
    OutcomeWindow,
    displayed_status,
    measure_from_samples,
)
from src.solana.programs import (
    NETWORK,
    PUMP_FUN_PROGRAM,
    SPL_TOKEN_PROGRAM,
    TOKEN_2022_PROGRAM,
    WRAPPED_SOL_MINT,
    LaunchSource,
)
from tests.solana.fixture_builder import (
    PUMP_CREATE_V2,
    V_SOL,
    get_transaction,
    key,
    pump_create,
)
from tests.solana.test_adapters import PUMP_ACCOUNTS, decode_all, full

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


# --- A: PumpPortal adapter -----------------------------------------------------------


def test_only_the_two_free_subscriptions_can_ever_be_sent():
    assert ALLOWED_METHODS == {"subscribeNewToken", "subscribeMigration"}
    for method in ALLOWED_METHODS:
        assert json.loads(subscription_message(method)) == {"method": method}
    for method in (*PAID_METHODS, "unsubscribeNewToken", "trade-local", "", "subscribe"):
        with pytest.raises(ForbiddenSubscription):
            subscription_message(method)


@pytest.mark.parametrize(
    "url",
    [
        "wss://pumpportal.fun/api/data?api-key=secret",
        "ws://pumpportal.fun/api/data",
        "wss://pumpportal.fun/api/trade-local",
        "wss://evil.example/api/data",
        "wss://user:pw@pumpportal.fun/api/data",
        "https://pumpportal.fun/api/data",
    ],
)
def test_the_pumpportal_url_carries_no_key_and_reaches_no_trading_api(url):
    with pytest.raises(ValueError):
        checked_url(url)
    assert checked_url(PUMPPORTAL_URL) == PUMPPORTAL_URL


def _launch_message(**changes):
    scenario = build_scenario(NOW)
    return {**new_token_message(scenario.launches[0]), **changes}


def test_a_creation_message_becomes_a_claim_never_an_on_chain_fact():
    message = _launch_message()
    outcome = parse_message(json.dumps(message), NOW)
    claim = outcome.claim
    assert claim is not None and claim.kind == ClaimKind.NEW_TOKEN
    assert claim.signature == message["signature"] and claim.mint == message["mint"]
    assert claim.curve_account == message["bondingCurveKey"]
    assert "PROVIDER_CLAIM_PUMPPORTAL" in claim.flags
    assert "PROCESSED_COMMITMENT_STATED" in claim.flags
    # Provider numbers stay exact decimal text in UI units, never raw amounts or floats.
    assert claim.facts["v_sol_in_bonding_curve"] == "31.0"
    assert claim.facts["initial_buy_tokens"] == "35000000.5"
    assert "not raw on-chain amounts" in claim.facts["units"]
    assert claim.facts["creator"] == message["traderPublicKey"]
    assert len(claim.payload_sha256) == 64


@pytest.mark.parametrize(
    ("frame", "event"),
    [
        ("{not json", "frame_not_json"),
        ("[1, 2]", "frame_not_object"),
        (json.dumps({"message": "Successfully subscribed"}), "acknowledgement"),
        (json.dumps({"errors": "rate limited"}), "provider_error_message"),
        (json.dumps({"hello": 1}), "unknown_message"),
        (json.dumps({"txType": "buy", "mint": key("m")}), "unexpected_tx_type"),
        # Counter keys are fixed: provider text never becomes a key.
        (json.dumps({"txType": "x\u0000" + "y" * 50}), "unexpected_tx_type"),
        (json.dumps(_launch_message(pool="bonk")), "foreign_pool"),
        (json.dumps(_launch_message(pool="pu\u0000mp")), "pool_invalid"),
        # A curve that is not the pump.fun curve of the stated mint links one
        # token's curve to another's mint: refused.
        (
            json.dumps(_launch_message(bondingCurveKey=key("other-curve"))),
            "curve_not_derived_from_mint",
        ),
        (json.dumps(_launch_message(bondingCurveKey=None)), "new_token_without_bonding_curve"),
        (json.dumps(_launch_message(signature="short")), "claim_without_signature_or_mint"),
        (json.dumps(_launch_message(mint="0OIl")), "claim_without_signature_or_mint"),
        (json.dumps(_launch_message(pool=["x"])), "pool_invalid"),
    ],
)
def test_anything_the_parser_does_not_understand_is_counted_not_guessed(frame, event):
    outcome = parse_message(frame, NOW)
    assert outcome.claim is None and outcome.event == event


def test_bad_labels_and_numbers_become_unknown_with_a_flag():
    outcome = parse_message(
        json.dumps(_launch_message(name="x" * 600, symbol=7, marketCapSol="lots", solAmount=True)),
        NOW,
    )
    claim = outcome.claim
    assert claim is not None
    assert claim.facts["name"] is None and claim.facts["symbol"] is None
    assert {"NAME_INVALID", "SYMBOL_INVALID"} <= set(claim.flags)
    assert claim.facts["market_cap_sol"] is None and claim.facts["sol_amount"] is None


@pytest.mark.parametrize(
    "value",
    ["a\u0000b", "\ud800", "tab\tsep", "del\u007f", "c1\u0085"],
)
def test_labels_postgres_cannot_store_are_refused_with_a_flag(value):
    # json.dumps keeps the escapes, so the parser sees NUL / lone surrogates.
    frame = json.dumps(_launch_message(name=value, symbol=value, uri=value))
    claim = parse_message(frame, NOW).claim
    assert claim is not None
    assert claim.facts["name"] is None and claim.facts["symbol"] is None
    assert claim.facts["uri"] is None
    assert {"NAME_INVALID", "SYMBOL_INVALID", "URI_INVALID"} <= set(claim.flags)


@pytest.mark.parametrize(
    ("raw", "flag"),
    [
        ("1e50000000", "MARKET_CAP_SOL_OUT_OF_RANGE"),
        ("-1e2000000000", "MARKET_CAP_SOL_OUT_OF_RANGE"),
        ("1e-50", "MARKET_CAP_SOL_OUT_OF_RANGE"),
        ("1." + "1" * 60, "MARKET_CAP_SOL_OUT_OF_RANGE"),
    ],
)
def test_huge_or_overprecise_provider_numbers_are_dropped_not_expanded(raw, flag):
    message = json.dumps(_launch_message()).replace(
        '"marketCapSol": ', '"marketCapSol": ' + raw + ', "_x": '
    )
    claim = parse_message(message, NOW).claim
    assert claim is not None
    assert claim.facts["market_cap_sol"] is None and flag in claim.flags
    assert len(json.dumps(claim.facts)) < 4_000  # nothing expanded


def test_the_curve_check_matches_real_pump_fun_launches():
    # mint / curve pairs of real LIVE01 launches would be read from the chain;
    # here the fixture derives curves the same way and a foreign curve fails.
    scenario = build_scenario(NOW)
    for launch in scenario.launches:
        assert is_bonding_curve_of(launch.curve, launch.mint)
    first, second = scenario.launches[:2]
    assert not is_bonding_curve_of(first.curve, second.mint)
    assert not is_bonding_curve_of("not-base58-0OIl", first.mint)
    assert not is_bonding_curve_of(None, first.mint)


def test_a_migration_claim_with_a_foreign_curve_keeps_no_curve():
    scenario = build_scenario(NOW)
    message = {
        **new_token_message(scenario.launches[0]),
        "txType": "migrate",
        "pool": "pump-amm",
        "bondingCurveKey": scenario.launches[1].curve,
    }
    claim = parse_message(json.dumps(message), NOW).claim
    assert claim is not None and claim.curve_account is None
    assert "CURVE_NOT_DERIVED_FROM_MINT" in claim.flags


def test_a_migration_claim_needs_no_curve():
    claim = parse_message(
        json.dumps({"signature": key("s") + key("t")[:40], "mint": key("m"), "txType": "migrate"}),
        NOW,
    )
    # The signature above is not a 64-byte value: refused, not guessed.
    assert claim.claim is None
    scenario = build_scenario(NOW)
    good = {**new_token_message(scenario.launches[0]), "txType": "migrate", "pool": "pump-amm"}
    del good["bondingCurveKey"]
    parsed = parse_message(json.dumps(good), NOW).claim
    assert parsed is not None and parsed.kind == ClaimKind.MIGRATION
    assert parsed.curve_account is None


# --- B: account decoders -------------------------------------------------------------


def _bytes(account):
    return base64.b64decode(account["data"][0]), account["owner"]


def test_spl_mint_and_token_2022_extensions_are_read_as_facts():
    scenario = build_scenario(NOW)
    plain, t22 = scenario.launches[0], scenario.launches[2]
    facts = decode_mint(*_bytes(mint_account(plain)))
    assert facts.token_program == SPL_TOKEN_PROGRAM
    assert (facts.decimals, facts.supply_raw) == (6, 10**15)
    assert facts.mint_authority is None and facts.freeze_authority is None
    assert facts.extensions == ()
    extended = decode_mint(*_bytes(mint_account(t22)))
    assert extended.token_program == TOKEN_2022_PROGRAM
    assert extended.extensions == ("MetadataPointer", "TransferHook")
    assert extended.restrictive_extensions == ("TransferHook",)


def test_malformed_mints_are_refused():
    data, owner = _bytes(mint_account(build_scenario(NOW).launches[2]))
    with pytest.raises(AccountLayoutError):
        decode_mint(data[:50], owner)
    with pytest.raises(AccountLayoutError):
        decode_mint(data, PUMP_FUN_PROGRAM)
    with pytest.raises(AccountLayoutError):  # SPL Token mint with trailing data
        decode_mint(data, SPL_TOKEN_PROGRAM)
    broken = bytearray(data)
    broken[100] = 1  # padding must be zero
    with pytest.raises(AccountLayoutError):
        decode_mint(bytes(broken), TOKEN_2022_PROGRAM)
    uninitialised = bytearray(data)
    uninitialised[45] = 0
    with pytest.raises(AccountLayoutError):
        decode_mint(bytes(uninitialised), TOKEN_2022_PROGRAM)


def test_bonding_curve_full_and_older_shorter_layouts():
    scenario = build_scenario(NOW)
    launch, custom = scenario.launches[0], scenario.launches[3]
    data, owner = _bytes(curve_account(launch, complete=False))
    assert owner == PUMP_FUN_PROGRAM
    facts = decode_bonding_curve(data)
    assert facts.fields_present == 21 and facts.creator == launch.creator
    assert facts.quote_mint is None  # the documented default key: SOL-paired
    assert facts.virtual_quote_reserves == 31 * 10**9 and not facts.complete
    assert facts.created_at_slot == launch.slot
    assert decode_bonding_curve(_bytes(curve_account(custom, complete=True))[0]).quote_mint == (
        CUSTOM_QUOTE
    )
    # An account written before the trailing fields existed: they read as defaults.
    short = data[: 8 + 5 * 8 + 1 + 32]
    old = decode_bonding_curve(short)
    assert old.fields_present == 7 and old.quote_mint is None and old.created_at_slot is None
    with pytest.raises(AccountLayoutError):
        decode_bonding_curve(data[: 8 + 16])
    with pytest.raises(AccountLayoutError):
        decode_bonding_curve(bytes(8) + data[8:])
    assert data[:8] == BONDING_CURVE_DISCRIMINATOR


def test_token_account_owner_and_amount():
    from src.solana.live.pumpportal_fixture import token_account

    data, owner = _bytes(token_account(key("mint"), key("owner"), 123))
    facts = decode_token_account(data, owner)
    assert (facts.mint, facts.owner, facts.amount) == (key("mint"), key("owner"), 123)
    with pytest.raises(AccountLayoutError):
        decode_token_account(data[:100], owner)


# --- B: selective enrichment planning ------------------------------------------------


def _record(label: str, *, detected: datetime, flags=(), mint=True) -> LaunchRecord:
    return LaunchRecord(
        id=uuid4(),
        network=NETWORK,
        source=LaunchSource.PUMP_FUN,
        curve_kind=CurveKind.PUMP_BONDING_CURVE,
        curve_account=key(f"curve-{label}"),
        mint=key(f"mint-{label}") if mint else None,
        quote_mint=None,
        creator=None,
        token_program=None,
        name=None,
        symbol=label,
        uri=None,
        decimals=None,
        supply_raw=10**15,
        created_at=None,
        created_at_basis=None,
        first_detected_at=detected,
        first_signature=key(f"sig-{label}") + key(f"sig2-{label}")[:44],
        phase=LaunchPhase.BONDING_CURVE,
        price=None,
        liquidity_quote_raw=None,
        latest_slot=0,
        latest_evidence_at=detected,
        latest_evidence_basis=EvidenceBasis.RECEIVED_AT,
        missing_at_detection=(),
        flags=tuple(flags),
        is_fixture=True,
    )


def _candidate(record, *, reads=None, total=None, due=(), last_curve=None, attempts=None):
    return Candidate(
        record=record,
        reads=reads or {},
        not_found=0,
        attempts=attempts or {},
        total=total,
        due_windows=tuple(due),
        last_curve_read=last_curve,
    )


def test_new_launches_are_read_newest_first_with_migration_claims_ahead():
    old = _record("old", detected=NOW - timedelta(minutes=5))
    new = _record("new", detected=NOW - timedelta(seconds=5))
    migrating = _record("mig", detected=NOW - timedelta(hours=1), flags=("MIGRATION_CLAIMED",))
    read = _record("read", detected=NOW)
    work = plan(
        [
            _candidate(old),
            _candidate(new),
            _candidate(migrating),
            _candidate(read, reads={"CURVE": 1, "MINT": 1}),
        ],
        now=NOW,
        caps=EnrichmentCaps(account_batches=1),
    )
    assert [r.symbol for r in work.accounts] == ["mig", "new", "old"]
    assert work.credits() == 1  # 3 launches = 6 accounts = one getMultipleAccounts


def test_account_reads_are_capped_per_pass():
    records = [_record(f"L{i}", detected=NOW - timedelta(seconds=i)) for i in range(130)]
    work = plan([_candidate(r) for r in records], now=NOW, caps=EnrichmentCaps(account_batches=2))
    assert len(work.accounts) == 100 and work.credits() == 2


def test_curve_snapshots_are_planned_at_outcome_due_times_only():
    due_at = NOW - timedelta(seconds=10)
    due = _record("due", detected=NOW - timedelta(minutes=5))
    later = _record("later", detected=NOW - timedelta(minutes=1))
    done = _record("done", detected=NOW - timedelta(minutes=5))
    work = plan(
        [
            _candidate(
                due, reads={"CURVE": 1}, due=[due_at], last_curve=NOW - timedelta(minutes=5)
            ),
            _candidate(later, reads={"CURVE": 1}, due=[NOW + timedelta(minutes=4)]),
            _candidate(
                done, reads={"CURVE": 2}, due=[due_at], last_curve=NOW - timedelta(seconds=5)
            ),
        ],
        now=NOW,
        caps=EnrichmentCaps(),
    )
    assert [r.symbol for r in work.snapshots] == ["due"]


def test_holder_reads_take_signals_and_an_unbiased_sample_of_the_rest():
    caps = EnrichmentCaps(holder_reads=4, holders_sample_per_mille=1000)
    old = NOW - timedelta(minutes=10)
    strong = _record("strong", detected=old)
    weak = _record("weak", detected=old)
    unscored = _record("unscored", detected=old)
    young = _record("young", detected=NOW)
    work = plan(
        [
            _candidate(strong, reads={"CURVE": 1}, total=80),
            _candidate(weak, reads={"CURVE": 1}, total=10),
            _candidate(unscored, reads={"CURVE": 1}, total=None),
            _candidate(young, reads={"CURVE": 1}, total=90),
        ],
        now=NOW,
        caps=caps,
    )
    chosen = {r.symbol: was_sampled for r, was_sampled in work.holders}
    assert chosen["strong"] is False  # a signal
    assert chosen["weak"] is True and chosen["unscored"] is True  # sampled, not skipped
    assert "young" not in chosen  # too young to have holders worth reading
    assert work.credits() == 2 * len(work.holders)


def test_sampling_is_deterministic_and_proportional():
    mints = [key(f"m{i}") for i in range(4000)]
    first = [sampled(m, 50, "holders") for m in mints]
    assert first == [sampled(m, 50, "holders") for m in mints]
    assert 120 <= sum(first) <= 280  # ≈ 5 %
    assert not any(sampled(m, 0, "x") for m in mints) and not sampled(None, 1000, "x")


def test_latency_is_sampled_only_after_the_launch_landed_and_retried_at_most_twice():
    caps = EnrichmentCaps(latency_sample_per_mille=1000, latency_samples=5)
    landed = _record("landed", detected=NOW)
    unread = _record("unread", detected=NOW)
    tried = _record("tried", detected=NOW)
    work = plan(
        [
            _candidate(landed, reads={"CURVE": 1}),
            _candidate(unread),
            _candidate(tried, reads={"CURVE": 1}, attempts={"TX_TIME": 2}),
        ],
        now=NOW,
        caps=caps,
    )
    assert [r.symbol for r in work.latency] == ["landed"]


def test_holder_concentration_keeps_the_curve_vault_apart_and_is_not_whales():
    record = _record("h", detected=NOW).model_copy(update={"creator": key("creator")})
    facts = holder_facts(
        record,
        [("a", 600), ("b", 300), ("c", 100)],
        [record.curve_account, key("creator"), None],
    )
    record_supply = 10**15
    assert facts["curve_held_raw"] == "600"
    assert facts["top1_share_excl_curve"] == "0.000000"  # 300 of 10**15, rounded
    assert facts["top10_share_excl_curve"] == "0.000000" and record_supply == 10**15
    assert facts["owners_unknown"] == 1 and facts["creator_among_top"] is True
    assert "not WHALES" in facts["note"]


# --- C: cost model and provider ledger -----------------------------------------------


def test_documented_method_costs_and_unknown_methods_refused():
    assert helius_credits("getMultipleAccounts") == 1
    assert helius_credits("getSignatureStatuses") == 1
    assert helius_credits("getTransaction") == 10  # the higher of two documented values
    with pytest.raises(UnknownMethodCost):
        helius_credits("getProgramAccounts")
    assert helius_ws_credits(0) == 0 and helius_ws_credits(1) == 2
    assert helius_ws_credits(100_000) == 2 and helius_ws_credits(100_001) == 4


def test_the_helius_plan_keeps_at_least_a_fifth_of_the_free_credits():
    assert reserve_holds(HELIUS_PLAN)
    greedy = ProviderPlan(
        Provider.HELIUS_FREE, day=PeriodLimits(credits=30_000), month=PeriodLimits(credits=900_000)
    )
    assert not reserve_holds(greedy)
    assert PLANS[Provider.PUMPPORTAL_FREE].day.credits == 0  # free methods only


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _ledger(sessions, clock, *, plans=None, run_limits=None, key_name="RUN-TEST"):
    return ProviderLedger(
        sessions,
        plans or PLANS,
        run_key=key_name,
        run_limits=run_limits or {Provider.HELIUS_FREE: PeriodLimits(credits=50)},
        clock=clock,
    )


def _tight(day=10, month=25):
    return {
        **PLANS,
        Provider.HELIUS_FREE: ProviderPlan(
            Provider.HELIUS_FREE,
            day=PeriodLimits(credits=day),
            month=PeriodLimits(credits=month),
        ),
    }


async def _row(sessions, provider, period):
    async with sessions() as session:
        rows = (
            await session.execute(
                select(provider_budgets).where(
                    provider_budgets.c.provider == provider, provider_budgets.c.period == period
                )
            )
        ).all()
    return rows


async def test_a_spend_is_charged_to_day_month_and_run_at_once(live_sessions):
    clock = Clock(NOW)
    ledger = _ledger(live_sessions, clock)
    await ledger.spend(
        Provider.HELIUS_FREE,
        Spend(credits=10, requests=1, http_attempts=1, method="getTransaction"),
    )
    rows = {(r["period"]): r for r in await ledger_rows(live_sessions)}
    assert set(rows) == {"DAY", "MONTH", "RUN"}
    for row in rows.values():
        assert row["credits_used"] == 10 and row["requests"] == 1
        assert row["by_method"] == {"getTransaction": 1}
    assert (
        rows["DAY"]["period_start"] == "2026-12-06" and rows["MONTH"]["period_start"] == "2026-12"
    )
    assert rows["RUN"]["period_start"] == "RUN-TEST"


async def test_a_spend_past_a_limit_changes_nothing_and_stays_exhausted(live_sessions):
    clock = Clock(NOW)
    ledger = _ledger(live_sessions, clock, plans=_tight(day=10))
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=8))
    with pytest.raises(BudgetExhausted) as refused:
        await ledger.spend(Provider.HELIUS_FREE, Spend(credits=3))
    assert refused.value.code == "HELIUS_FREE_DAY_CREDITS_EXHAUSTED"
    rows = {r["period"]: r for r in await ledger_rows(live_sessions)}
    assert all(row["credits_used"] == 8 for row in rows.values())  # rolled back everywhere
    assert rows["DAY"]["exhausted"] == "HELIUS_FREE_DAY_CREDITS_EXHAUSTED"
    # No reset: even a spend that would fit, and a restarted ledger, are refused today.
    restarted = _ledger(live_sessions, clock, plans=_tight(day=10))
    with pytest.raises(BudgetExhausted):
        await restarted.spend(Provider.HELIUS_FREE, Spend(credits=1))
    assert await restarted.exhausted(Provider.HELIUS_FREE) == "HELIUS_FREE_DAY_CREDITS_EXHAUSTED"


async def test_day_and_month_roll_over_but_the_run_key_never_does(live_sessions):
    clock = Clock(datetime(2026, 12, 31, 23, 59, tzinfo=UTC))
    ledger = _ledger(live_sessions, clock, plans=_tight(day=10, month=100))
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=10))
    with pytest.raises(BudgetExhausted):
        await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))
    clock.now = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)  # new day and new month
    assert await ledger.exhausted(Provider.HELIUS_FREE) is None
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=10))
    starts = sorted((r["period"], r["period_start"]) for r in await ledger_rows(live_sessions))
    assert ("DAY", "2027-01-01") in starts and ("MONTH", "2027-01") in starts
    run = [r for r in await ledger_rows(live_sessions) if r["period"] == "RUN"]
    assert len(run) == 1 and run[0]["credits_used"] == 20
    # The approval's run budget (50) runs out across days and stays exhausted.
    clock.now = datetime(2027, 1, 2, 0, 1, tzinfo=UTC)
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=10))
    clock.now = datetime(2027, 1, 3, 0, 1, tzinfo=UTC)
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=10))
    clock.now = datetime(2027, 1, 4, 0, 1, tzinfo=UTC)
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=9))  # run: 49 of 50
    clock.now = datetime(2027, 1, 5, 0, 1, tzinfo=UTC)
    with pytest.raises(BudgetExhausted) as refused:
        await ledger.spend(Provider.HELIUS_FREE, Spend(credits=2))
    assert refused.value.code == "HELIUS_FREE_RUN_CREDITS_EXHAUSTED"
    clock.now = datetime(2027, 2, 1, 0, 1, tzinfo=UTC)  # a new month does not revive it
    with pytest.raises(BudgetExhausted):
        await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))


async def test_changed_limits_for_an_open_period_are_refused(live_sessions):
    clock = Clock(NOW)
    await _ledger(live_sessions, clock, plans=_tight(day=10)).spend(
        Provider.HELIUS_FREE, Spend(credits=1)
    )
    with pytest.raises(LimitsChanged):
        await _ledger(live_sessions, clock, plans=_tight(day=99)).spend(
            Provider.HELIUS_FREE, Spend(credits=1)
        )


async def test_providers_are_independent_free_discovery_continues(live_sessions):
    clock = Clock(NOW)
    ledger = _ledger(live_sessions, clock, plans=_tight(day=1))
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))
    with pytest.raises(BudgetExhausted):
        await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))
    await ledger.spend(Provider.PUMPPORTAL_FREE, Spend(ws_messages=1, ws_bytes=500))
    assert await ledger.exhausted(Provider.PUMPPORTAL_FREE) is None
    with pytest.raises(BudgetExhausted):  # free means free: any credit is refused
        await ledger.spend(Provider.PUMPPORTAL_FREE, Spend(credits=1))


async def test_concurrent_spends_never_pass_a_limit_together(live_sessions):
    clock = Clock(NOW)
    ledger = _ledger(live_sessions, clock, plans=_tight(day=20, month=1000))
    await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))  # rows exist

    async def one() -> bool:
        try:
            await ledger.spend(Provider.HELIUS_FREE, Spend(credits=1))
            return True
        except BudgetExhausted:
            return False

    results = await asyncio.gather(*(one() for _ in range(40)), return_exceptions=True)
    successes = [r for r in results if r is True]
    assert len(successes) <= 19
    rows = {r["period"]: r for r in await ledger_rows(live_sessions)}
    assert rows["DAY"]["credits_used"] == 1 + len(successes) <= 20


def test_negative_spends_are_refused():
    with pytest.raises(ValueError):
        Spend(credits=-1)


# --- D: quote mint, outcome status ---------------------------------------------------

CREATED = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def test_the_default_quote_key_is_sol_by_the_documented_rule_and_flagged():
    (launch,) = decode_all(
        full(
            PUMP_FUN_PROGRAM,
            PUMP_CREATE_V2,
            PUMP_ACCOUNTS,
            pump_create("Q", CREATED, quote_mint="1" * 32),
        )
    )
    assert launch.quote_mint == WRAPPED_SOL_MINT and launch.price is not None
    assert pumpfun.SOL_BY_IDL_DEFAULT in launch.flags


def test_a_custom_quote_uses_the_quote_fields_and_is_never_sol():
    custom = key("custom-quote")
    (launch,) = decode_all(
        full(
            PUMP_FUN_PROGRAM,
            PUMP_CREATE_V2,
            PUMP_ACCOUNTS,
            pump_create("Q", CREATED, quote_mint=custom, virtual_quote=7_000),
        )
    )
    assert launch.quote_mint == custom
    assert launch.price is not None and launch.price.quote_raw == 7_000
    assert launch.price.quote_mint == custom
    assert pumpfun.SOL_FIELDS_DIFFER in launch.flags
    assert V_SOL != 7_000


def test_overdue_pending_windows_show_incomplete_when_no_observer_runs():
    due = NOW - timedelta(minutes=10)
    stopped = displayed_status("PENDING", due, now=NOW, observer_running=False)
    assert stopped["status"] == "INCOMPLETE_OBSERVATION" and stopped["derived"] is True
    running = displayed_status("PENDING", due, now=NOW, observer_running=True)
    assert running["status"] == "PENDING" and running["overdue"] is True
    fresh = displayed_status(
        "PENDING", NOW - timedelta(seconds=30), now=NOW, observer_running=False
    )
    assert fresh["status"] == "PENDING" and fresh["derived"] is False
    measured = displayed_status("MEASURED", due, now=NOW, observer_running=False)
    assert measured == {
        "status": "MEASURED",
        "derived": False,
        "overdue": False,
        "derived_reasons": [],
    }


def _window(due: datetime) -> OutcomeWindow:
    return OutcomeWindow(launch_id=uuid4(), window_seconds=300, due_at=due)


def _sample(at, price, *, complete=False):
    return CurveSample(
        read_at=at,
        slot=1,
        price=None if price is None else Fraction(price),
        liquidity_quote_raw=5,
        complete=complete,
    )


def test_point_sample_outcomes_never_invent_trades_or_extremes():
    record = _record("o", detected=NOW)
    due = NOW + timedelta(minutes=5)
    window = _window(due)
    samples = [_sample(NOW + timedelta(seconds=3), 2), _sample(due + timedelta(seconds=20), 3)]
    result = measure_from_samples(window, record, samples, now=due + timedelta(minutes=1))
    assert result.status == OutcomeStatus.MEASURED
    m = result.measurement
    assert m is not None and Decimal(m.price_change or "nan") == Decimal("0.5")
    assert m.trades is None and m.buys is None and m.max_rise is None
    assert "TRADES_NOT_OBSERVED" in m.reasons and "EXTREMES_UNKNOWN_BETWEEN_SAMPLES" in m.reasons
    # No read at the due time: incomplete, no value.
    missed = measure_from_samples(window, record, samples[:1], now=due + timedelta(minutes=5))
    assert missed.status == OutcomeStatus.INCOMPLETE_OBSERVATION
    assert missed.measurement is not None and missed.measurement.end_price is None
    # Still within the tolerance: wait for the read.
    waiting = measure_from_samples(window, record, samples[:1], now=due + timedelta(seconds=10))
    assert waiting.status == OutcomeStatus.PENDING
    closed = measure_from_samples(
        window,
        record,
        [samples[0], _sample(due, 4, complete=True)],
        now=due + timedelta(minutes=2),
    )
    assert closed.status == OutcomeStatus.CURVE_CLOSED
    assert closed.measurement is not None and closed.measurement.end_price is None
    no_ref = measure_from_samples(
        window, record, [_sample(due, None)], now=due + timedelta(minutes=2)
    )
    assert no_ref.status == OutcomeStatus.NO_REFERENCE


def test_claim_launches_score_activity_unknown_never_low():
    from src.solana.scoring import Dimension, ScoreConfig, score_launch

    record = launch_from_claim(_claim(), is_fixture=True)
    later = record.first_detected_at + timedelta(minutes=10)
    score = score_launch(record, [], now=later, config=ScoreConfig())
    for item in score.dimensions:
        if item.dimension in (Dimension.SPEED, Dimension.WHALES, Dimension.PULSE):
            assert item.band is None
            assert item.reason == "TRADES_NOT_OBSERVED_FOR_CLAIM_DISCOVERY"


# --- claims ------------------------------------------------------------------------------


def _claim(launch_index=0, **changes):
    scenario = build_scenario(NOW)
    message = {**new_token_message(scenario.launches[launch_index]), **changes}
    claim = parse_message(json.dumps(message), NOW).claim
    assert claim is not None
    return claim


def test_a_launch_from_a_claim_leaves_every_chain_fact_unknown():
    record = launch_from_claim(_claim(), is_fixture=True)
    assert record.quote_mint is None  # not defaulted to SOL
    assert record.creator is None and record.price is None and record.decimals is None
    assert record.created_at is None and record.detection_latency_ms is None
    assert {"PROVIDER_CLAIM_PUMPPORTAL", "UNVERIFIED_ON_CHAIN", "SLOT_UNKNOWN"} <= set(record.flags)
    assert "slot" in record.missing_at_detection


async def test_duplicate_claims_and_migrations(live_sessions):
    sink = ClaimSink(live_sessions, is_fixture=True)
    first = await sink.accept(_claim())
    again = await sink.accept(_claim())
    assert first is not None and again == first
    assert sink.stats.launches_created == 1 and sink.stats.duplicate_claims == 1
    scenario = build_scenario(NOW)
    migration = {
        **new_token_message(scenario.launches[0]),
        "txType": "migrate",
        "signature": fixture_signature("mig"),
        "pool": "pump-amm",
    }
    del migration["bondingCurveKey"]
    claim = parse_message(json.dumps(migration), NOW).claim
    assert claim is not None
    assert await sink.accept(claim) == first
    views = Views(live_sessions)
    row = (await views.launches(now=NOW))["items"][0]
    assert "MIGRATION_CLAIMED" in row["flags"] and row["phase"] == "BONDING_CURVE"
    assert row["discovery_basis"] == "PROVIDER_CLAIM" and row["verified_on_chain"] is False
    detail = await views.launch(uuid4(), now=NOW)
    assert detail is None
    async with live_sessions() as session:
        stored = (await session.execute(select(provider_claims))).all()
    assert len(stored) == 2 and {row.kind for row in stored} == {"NEW_TOKEN", "MIGRATION"}


# --- end to end: combined observer on the synthetic providers ------------------------


def _combined(live_sessions, *, helius_credits_limit=500, duration=12.0, caps=None, helius=None):
    start = datetime.now(UTC)
    scenario = build_scenario(start, speed=4)
    ws = PumpPortalFixturePort(scenario)
    http = (helius or HeliusFixturePort)(scenario, ws)
    observer = CombinedObserver(
        CombinedConfig(
            mode=CombinedMode.FIXTURE,
            approval_key=f"FIXTURE-{uuid4().hex[:8]}",
            duration_seconds=duration,
            run_limits={
                Provider.HELIUS_FREE: PeriodLimits(credits=helius_credits_limit),
                Provider.PUMPPORTAL_FREE: PeriodLimits(credits=0, ws_messages=1000),
            },
            caps=caps
            or EnrichmentCaps(
                holders_min_age=timedelta(0),
                holders_sample_per_mille=1000,
                latency_sample_per_mille=1000,
                latency_samples=2,
            ),
            pass_seconds=2,
            heartbeat_seconds=0.5,
            min_reconnect_seconds=0.5,
        ),
        sessions=live_sessions,
        ws_port=ws,
        ws_url=PUMPPORTAL_URL,
        http_port=http,
        http_url="fixture://helius",
        provider_hosts="fixture://pumpportal+fixture://helius",
    )
    return observer, scenario, ws, http


async def test_combined_discovery_enriches_selectively_and_records_gaps(live_sessions):
    observer, scenario, ws, http = _combined(live_sessions)
    result = await observer.run(asyncio.Event())
    assert result.stop_reason == "DURATION_REACHED"
    # Only the two free subscriptions were ever sent, on every connection.
    assert set(ws.sent) == ALLOWED_METHODS and ws.connections == 2
    assert all(url == PUMPPORTAL_URL for url in ws.urls)
    assert set(http.calls) <= {
        "getMultipleAccounts",
        "getSignatureStatuses",
        "getTokenLargestAccounts",
        "getTransaction",
    }
    stats = result.stats
    assert stats["ws_events"]["unexpected_tx_type"] == 1
    assert stats["ws_events"]["foreign_pool"] == 1
    assert stats["claims"]["duplicate_claims"] == 1
    assert len(stats["gaps"]) == 1 and stats["helius_paused"] is None
    views = Views(live_sessions)
    items = {row["symbol"]: row for row in (await views.launches(now=datetime.now(UTC)))["items"]}
    assert "P7" not in items  # sent during the outage: lost, not recovered
    assert items["P4"]["price"]["quote_mint"] == CUSTOM_QUOTE  # custom quote, never SOL
    assert items["P1"]["price"]["quote_mint"] == WRAPPED_SOL_MINT
    assert items["P5"]["verified_on_chain"] is False and items["P5"]["evidence_quality"] == "LOW"
    assert items["P1"]["verified_on_chain"] is True
    status = await views.status(now=datetime.now(UTC))
    budgets = status["providers"]["budgets"]
    helius = [r for r in budgets if r["provider"] == "HELIUS_FREE"]
    assert {r["period"] for r in helius} == {"DAY", "MONTH", "RUN"}
    assert all(r["credits_used"] > 0 and r["exhausted"] is None for r in helius)
    pumpportal = [r for r in budgets if r["provider"] == "PUMPPORTAL_FREE"]
    assert all(r["credits_used"] == 0 and r["reconnects"] == 1 for r in pumpportal)
    assert status["data_origin"] == "FIXTURE"
    async with live_sessions() as session:
        snapshots = (await session.execute(select(account_snapshots))).all()
    kinds = {(row.kind, row.status) for row in snapshots}
    assert ("MINT", "DECODED") in kinds and ("CURVE", "DECODED") in kinds
    t22 = [
        row.facts
        for row in snapshots
        if row.kind == "MINT" and row.status == "DECODED" and row.facts["extensions"]
    ]
    assert t22 and t22[0]["restrictive_extensions"] == ["TransferHook"]
    assert t22[0]["verdict"] == "NOT_ASSESSED"


async def test_an_exhausted_helius_budget_pauses_enrichment_and_discovery_goes_on(
    live_sessions,
):
    observer, *_ = _combined(live_sessions, helius_credits_limit=1)
    result = await observer.run(asyncio.Event())
    assert result.stop_reason == "DURATION_REACHED"  # not a budget stop
    assert result.stats["helius_paused"] == "HELIUS_FREE_RUN_CREDITS_EXHAUSTED"
    assert result.stats["claims"]["launches_created"] >= 6  # discovery continued
    rows = [r for r in await ledger_rows(live_sessions) if r["provider"] == "HELIUS_FREE"]
    assert all(r["credits_used"] <= 1 for r in rows)


async def test_an_exhausted_discovery_budget_stops_the_run_fail_closed(live_sessions):
    observer, *_ = _combined(live_sessions)
    observer.config.run_limits[Provider.PUMPPORTAL_FREE] = PeriodLimits(credits=0, ws_messages=3)
    observer.ledger.run_limits = dict(observer.config.run_limits)
    result = await observer.run(asyncio.Event())
    assert result.stop_reason == "BUDGET_EXHAUSTED:PUMPPORTAL_FREE_RUN_WS_MESSAGES_EXHAUSTED"


async def test_after_the_stop_overdue_windows_read_incomplete_not_pending(live_sessions):
    observer, *_ = _combined(live_sessions, duration=6.0)
    await observer.run(asyncio.Event())
    views = Views(live_sessions)
    later = datetime.now(UTC) + timedelta(minutes=10)
    status = await views.status(now=later)
    assert status["outcomes"]["300"].get("INCOMPLETE_OBSERVATION", 0) >= 1
    assert "PENDING" not in status["outcomes"]["300"]
    assert status["outcomes_derived"] >= 1
    item = (await views.launches(now=later))["items"][0]
    detail = await views.launch(__import__("uuid").UUID(item["id"]), now=later)
    assert detail is not None
    first = detail["outcomes"][0]
    assert first["stored_status"] == "PENDING" and first["derived"] is True
    assert first["measurement"] is None  # nothing invented


async def test_the_cockpit_reads_a_schema_v1_database_without_v2_sections(live_sessions):
    views = Views(live_sessions, schema_version=1)
    status = await views.status(now=NOW)
    assert status["providers"] == {"available": False, "reason": "SCHEMA_V1"}
    assert status["schema_version"] == 1


def test_the_get_transaction_fixture_shape_is_unchanged():
    # The latency sample reads only blockTime/slot; the Stage 01 builder stays valid.
    tx = get_transaction(
        "x",
        slot=1,
        block_time=CREATED,
        program=PUMP_FUN_PROGRAM,
        outer_data=PUMP_CREATE_V2,
        outer_accounts=PUMP_ACCOUNTS,
        payloads=[pump_create("X", CREATED)],
    )
    assert tx["blockTime"] == int(CREATED.timestamp())


# --- review findings: claims become evidence only when mint and curve agree ----------


class _HostileHelius(HeliusFixturePort):
    """P1's curve is owned by another program; P2's signature answers with a
    transaction that never touched P2's accounts."""

    def _account(self, address):
        answer = super()._account(address)
        if answer is not None and address == self.scenario.launches[0].curve:
            return {**answer, "owner": SPL_TOKEN_PROGRAM}
        return answer

    async def post(self, url, body, *, timeout_seconds):
        reply = await super().post(url, body, timeout_seconds=timeout_seconds)
        request = json.loads(body)
        if request["method"] == "getTransaction":
            data = json.loads(reply.body)
            if data["result"] is not None:
                data["result"]["transaction"]["message"]["accountKeys"] = [key("someone-else")]
            return dataclasses.replace(reply, body=json.dumps(data).encode())
        return reply


async def test_a_claim_stays_unverified_unless_mint_and_its_own_curve_decode(live_sessions):
    observer, *_ = _combined(live_sessions, helius=_HostileHelius)
    await observer.run(asyncio.Event())
    views = Views(live_sessions)
    items = {row["symbol"]: row for row in (await views.launches(now=datetime.now(UTC)))["items"]}
    # P1: the mint decoded, the curve did not (wrong owner) — still a claim.
    assert items["P1"]["verified_on_chain"] is False
    assert "UNVERIFIED_ON_CHAIN" in items["P1"]["flags"]
    assert items["P1"]["price"] is None or items["P1"]["price"]["raw"] is None
    async with live_sessions() as session:
        rows = (await session.execute(select(account_snapshots))).all()
    statuses = {(row.kind, row.status) for row in rows}
    assert ("CURVE", "OWNER_MISMATCH") in statuses
    # A transaction that is not the launch's never sets its creation time.
    assert ("TX_TIME", "NOT_THIS_LAUNCH") in statuses
    assert ("TX_TIME", "DECODED") not in statuses
    assert all(row["created_at"] is None for row in items.values())


def _create_tx(launch, *, discriminator=(24, 30, 200, 40, 5, 28, 7, 119), err=None, inner=False):
    keys = [key("creator"), launch.mint, key("authority"), PUMP_FUN_PROGRAM]
    instruction = {
        "programIdIndex": 3,
        "accounts": [1, 2, 4, 0],  # index 4: the curve, loaded from a lookup table
        "data": b58encode(bytes(discriminator) + b"rest"),
    }
    meta = {"err": err, "loadedAddresses": {"writable": [launch.curve], "readonly": []}}
    message = {"accountKeys": keys, "instructions": [] if inner else [instruction]}
    if inner:
        meta["innerInstructions"] = [{"index": 0, "instructions": [instruction]}]
    return {"blockTime": 1, "meta": meta, "transaction": {"message": message}}


def test_a_block_time_counts_only_for_the_launch_creating_transaction():
    scenario = build_scenario(NOW)
    launch, other = scenario.launches[:2]
    record = launch_from_claim(
        parse_message(json.dumps(new_token_message(launch)), NOW).claim, is_fixture=True
    )
    assert _creates_launch(_create_tx(launch), record)
    assert _creates_launch(_create_tx(launch, inner=True), record)  # via a router (CPI)
    assert _creates_launch(
        _create_tx(launch, discriminator=(214, 144, 76, 236, 95, 139, 49, 180)), record
    )
    # A later trade on the same token, a failed create, another launch's create.
    assert not _creates_launch(_create_tx(launch, discriminator=(1, 2, 3, 4, 5, 6, 7, 8)), record)
    assert not _creates_launch(_create_tx(launch, err={"InstructionError": [0, {}]}), record)
    assert not _creates_launch(_create_tx(other), record)
    assert not _creates_launch({**_create_tx(launch), "meta": None}, record)
    broken = _create_tx(launch)
    broken["transaction"]["message"]["instructions"][0]["accounts"] = [99, 2, 4]
    assert not _creates_launch(broken, record)
    # Real create data carries name, symbol, uri and creator: ~200 bytes,
    # ~270 base58 characters — longer than any address.
    long = _create_tx(launch)
    long["transaction"]["message"]["instructions"][0]["data"] = b58encode(
        bytes([24, 30, 200, 40, 5, 28, 7, 119]) + b"n" * 200
    )
    assert len(long["transaction"]["message"]["instructions"][0]["data"]) > 128
    assert _creates_launch(long, record)
    # Malformed shapes are "not this launch", never a crash.
    for change in (
        lambda tx: tx["transaction"]["message"].update(instructions=5),
        lambda tx: tx["meta"].update(innerInstructions=True),
        lambda tx: tx["meta"].update(innerInstructions=[{"instructions": 7}]),
        lambda tx: tx["meta"].update(loadedAddresses={"writable": 3, "readonly": []}),
        lambda tx: tx["meta"].update(loadedAddresses={"writable": [1], "readonly": []}),
        lambda tx: tx["meta"].update(loadedAddresses="x"),
        lambda tx: tx["transaction"]["message"]["instructions"][0].update(programIdIndex=True),
    ):
        shaped = _create_tx(launch)
        change(shaped)
        assert not _creates_launch(shaped, record)


# A real pump.fun launch observed in LIVE01 (public on-chain addresses).
LIVE01_MINT = "G5tam9SzJVRzGXH3Y8u81Nt6V7jYVFms43FrkCEzpump"
LIVE01_CURVE = "14HG5XYsv5Fd4w6WXtm36VyN7RF885E5zPecfMVxLmAu"


def test_the_curve_check_holds_for_a_real_mainnet_launch():
    assert is_bonding_curve_of(LIVE01_CURVE, LIVE01_MINT)
    assert not is_bonding_curve_of(LIVE01_CURVE, key("another-mint"))


def test_provider_numbers_beyond_decimals_range_or_negative_never_crash_or_store():
    # Exponents beyond Decimal's range raise during JSON parsing itself.
    for frame in ('{"x":1e1000000000000000000}', '{"txType":"create","v":-1e9999999999999999999}'):
        assert parse_message(frame, NOW).event == "frame_not_json"
    claim = parse_message(json.dumps(_launch_message(marketCapSol=-5, solAmount=0)), NOW).claim
    assert claim is not None
    assert claim.facts["market_cap_sol"] is None and "MARKET_CAP_SOL_OUT_OF_RANGE" in claim.flags
    assert claim.facts["sol_amount"] == "0"


def test_an_unproven_claim_gets_its_accounts_read_again_a_bounded_number_of_times():
    launch = build_scenario(NOW).launches[0]
    record = launch_from_claim(
        parse_message(json.dumps(new_token_message(launch)), NOW).claim, is_fixture=True
    )

    def candidate(reads, attempts):
        return Candidate(
            record=record,
            reads=reads,
            not_found=0,
            attempts=attempts,
            total=None,
            due_windows=(),
            last_curve_read=None,
        )

    caps = EnrichmentCaps()
    # Curve decoded, mint not yet: read again (claims stay unproven otherwise).
    assert plan([candidate({"CURVE": 1}, {"CURVE": 1, "MINT": 1})], now=NOW, caps=caps).accounts
    # Bounded: after MAX_NOT_FOUND_READS mint attempts it stops.
    assert not plan([candidate({"CURVE": 1}, {"CURVE": 3, "MINT": 3})], now=NOW, caps=caps).accounts
    # A proven launch is not read again.
    proven = record.model_copy(update={"flags": ("PROVIDER_CLAIM_PUMPPORTAL",)})
    assert not plan(
        [dataclasses.replace(candidate({"CURVE": 1, "MINT": 1}, {}), record=proven)],
        now=NOW,
        caps=caps,
    ).accounts


async def test_only_the_two_free_subscriptions_can_leave_the_process():
    sent = []

    class Inner:
        async def send(self, text):
            sent.append(text)

    guard = GuardedConnection(Inner())
    for method in sorted(ALLOWED_METHODS):
        await guard.send(subscription_message(method))
    for text in (
        json.dumps({"method": "subscribeTokenTrade", "keys": [key("m")]}),
        json.dumps({"method": "subscribeNewToken", "keys": [key("m")]}),
        json.dumps({"method": "subscribeAccountTrade"}),
        '{"action": "buy"}',
        '{"method": "subscribeNewToken", "method": "subscribeTokenTrade"}',
        '{"method":"subscribeNewToken","keys":[]}',
        '{"method": "subscribeNewToken"}',  # not the exact frame the client builds
        "not json",
    ):
        with pytest.raises(ForbiddenSubscription):
            await guard.send(text)
    assert [json.loads(text)["method"] for text in sent] == sorted(ALLOWED_METHODS)


@pytest.mark.parametrize(
    ("finality", "verified"),
    [("FINALIZED", True), ("CONFIRMED", True), (None, True), ("DROPPED", False), ("FAILED", False)],
)
def test_accounts_read_does_not_verify_a_dropped_or_failed_claim(live_sessions, finality, verified):
    launch = build_scenario(NOW).launches[0]
    record = launch_from_claim(
        parse_message(json.dumps(new_token_message(launch)), NOW).claim, is_fixture=True
    )
    read = record.model_copy(
        update={
            "flags": tuple(
                f for f in record.flags if f not in {"UNVERIFIED_ON_CHAIN", "SLOT_UNKNOWN"}
            )
        }
    )
    row = Views(live_sessions)._row(read, None, finality, NOW)
    assert row["verified_on_chain"] is verified
    assert Views(live_sessions)._row(record, None, finality, NOW)["verified_on_chain"] is False
