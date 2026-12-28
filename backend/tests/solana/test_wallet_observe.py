"""The observation (schema v12): switches, budgets, security readings, account
states, PumpSwap pools, and that nothing of it happens while it is off.

Offline: every mint, account and answer is SYNTHETIC, the socket and the reads
are in-memory fakes, the ledger is a fixture ledger. No provider is called.
"""

import asyncio
import base64
import json
import struct
from collections.abc import Sequence
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, insert, select

from src.solana.accounts import BONDING_CURVE_DISCRIMINATOR
from src.solana.address import decode_fixed
from src.solana.live.ws import WsClosed
from src.solana.programs import PUMP_FUN_PROGRAM, SPL_TOKEN_PROGRAM, WRAPPED_SOL_MINT
from src.solana.providerbudget.ledger import ApprovalState
from src.solana.wallets import discovery as dc
from src.solana.wallets import enrichseries as es
from src.solana.wallets import sql as t
from src.solana.wallets.analysis import ProviderUnavailable
from src.solana.wallets.helius import MAX_ACCOUNT_DATA_CHARS, HeliusProviderPort
from src.solana.wallets.observe import operate, policy, pools, reader, security, service, states
from src.solana.wallets.observe import store as ob
from src.solana.wallets.observe.budget import DayGate
from src.solana.wallets.research import runner as research_runner
from tests.solana.pilot_support import mint_account
from tests.solana.test_wallet_discovery import (
    SERIES,
    FakePort,
    continuous_controller,
    continuous_rig,
    market,
    stop_after,
)
from tests.solana.test_wallet_enrichment import T0, rows
from tests.solana.test_wallet_intelligence import key

MINT = key("observe-mint", on_curve=False)
CURVE = dc.bonding_curve_address(MINT)
OTHER = key("observe-migrated", on_curve=False)
CREATOR = key("observe-creator")
SOL = 1_000_000_000
SUPPLY = 10**15


def curve_account(
    real_sol: int = 5 * SOL, *, complete: bool = False, mayhem: bool = False
) -> dict[str, Any]:
    vq = 30 * SOL + real_sol
    vt = 30 * SOL * 1_073_000_000_000_000 // vq
    body = b"".join(
        n.to_bytes(8, "little")
        for n in (vt, vq, 0 if complete else vt - 279_900_000_000_000, real_sol, SUPPLY)
    )
    body += bytes([complete]) + decode_fixed(CREATOR, 32) + bytes([mayhem])
    return {
        "owner": PUMP_FUN_PROGRAM,
        "lamports": 1,
        "data": base64.b64encode(BONDING_CURVE_DISCRIMINATOR + body).decode(),
    }


def token_account(owner: str, amount: int, mint: str = MINT) -> dict[str, Any]:
    data = decode_fixed(mint, 32) + decode_fixed(owner, 32) + amount.to_bytes(8, "little")
    data += bytes(36) + b"\x01" + bytes(165 - 109)
    return {
        "owner": SPL_TOKEN_PROGRAM,
        "lamports": 1,
        "data": base64.b64encode(data).decode(),
    }


HOLDERS = [key(f"observe-holder-{n}") for n in range(5)]
ACCOUNTS = [key(f"observe-token-account-{n}", on_curve=False) for n in range(6)]


def largest(share: float = 0.01) -> dict[str, Any]:
    amounts = [SUPPLY * 7 // 10, *[int(SUPPLY * share)] * 5]
    return {
        "slot": 900,
        "accounts": [
            {"address": a, "amount": str(n)} for a, n in zip(ACCOUNTS, amounts, strict=True)
        ],
    }


def accounts_of(share: float = 0.01, **mint: Any) -> dict[str, Any]:
    found = {MINT: mint_account(**mint), CURVE: curve_account()}
    owners = [CURVE, *HOLDERS]
    for address, owner, item in zip(ACCOUNTS, owners, largest(share)["accounts"], strict=True):
        found[address] = token_account(owner, int(item["amount"]))
    return found


def read(**change: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "mint": MINT,
        "curve_address": CURVE,
        "creator": CREATOR,
        "largest": largest(),
        "accounts": accounts_of(),
        "accounts_slot": 901,
        "known_at": T0,
        "source_key": "observe:test",
        "fixture": True,
    }
    return security.reading(**{**values, **change})


# --- 1 security readings ----------------------------------------------------------------------


def test_a_clean_market_is_verified_with_its_evidence():
    row = read()
    assert (row["verdict"], row["reasons"]) == ("PASS", [])
    facts = row["facts"]
    assert facts["slot"] == 901 and facts["holders_slot"] == 900
    assert facts["market"]["kind"] == "STANDARD" and facts["missing"] == []
    # the curve's vault is no holder; five wallets are
    assert facts["owner_kinds"] == {"CURVE_VAULT": 1, "WALLET": 5}
    assert float(facts["top10_share_excl_curve"]) == pytest.approx(0.05)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"accounts": accounts_of(authority=CREATOR)}, "MINT_AUTHORITY"),
        ({"accounts": accounts_of(freeze=CREATOR)}, "FREEZE_AUTHORITY"),
        ({"accounts": {**accounts_of(), CURVE: curve_account(mayhem=True)}}, "MAYHEM_MARKET"),
        ({"accounts": {**accounts_of(), CURVE: curve_account(complete=True)}}, "CURVE_COMPLETE"),
        ({"largest": largest(0.2), "accounts": accounts_of(0.2)}, "HOLDER_CONCENTRATION"),
    ],
)
def test_a_proven_risk_rejects(change, reason):
    row = read(**change)
    assert row["verdict"] == "FAIL"
    assert any(r.startswith(reason) for r in row["reasons"]), row["reasons"]


def test_what_was_not_read_is_never_a_pass():
    for change in (
        {"accounts": None, "accounts_slot": None},
        {"accounts": {**accounts_of(), CURVE: None}},
        {"accounts": {**accounts_of(), MINT: None}},
        {"largest": None},
    ):
        row = read(**change)
        assert row["verdict"] == "UNKNOWN" and row["facts"]["missing"], change


def test_a_reading_says_nothing_about_the_time_before_it_and_expires():
    state = security.state_of
    assert state("PASS", T0, T0 - timedelta(seconds=1)) == security.UNKNOWN
    assert state("PASS", T0, T0) == security.VERIFIED
    assert state("PASS", T0, T0 + timedelta(seconds=900)) == security.VERIFIED
    assert state("PASS", T0, T0 + timedelta(seconds=901)) == security.STALE
    assert state("FAIL", T0, T0 + timedelta(days=9)) == security.REJECTED
    assert state("UNKNOWN", T0, T0) == security.INCOMPLETE
    assert state(None, None, T0) == security.UNKNOWN


# --- 2 selection ------------------------------------------------------------------------------


def active(n: int, **change: Any) -> policy.Active:
    values: dict[str, Any] = {
        "mint": f"m{n:03d}",
        "curve": f"c{n:03d}",
        "kind": "STANDARD",
        "real_sol": 2 * SOL,
        "last_trade_at": T0 - timedelta(seconds=n),
        "watched": True,
    }
    return policy.Active(**{**values, **change})


def test_the_deep_list_takes_liquid_standard_curves_and_keeps_what_it_follows():
    items = [
        active(1),
        active(2, kind="MAYHEM"),
        active(3, real_sol=SOL // 10),
        active(4, complete=True),
        active(5, last_trade_at=T0 - timedelta(hours=2)),
        active(6, watched=False),  # its log watch ended: this is what the hour is for
    ]
    assert [m.mint for m in policy.deep_list(items, {}, T0)] == ["m001", "m006"]
    many = [active(n) for n in range(30)]
    followed = {"m029": T0 - timedelta(minutes=5)}
    chosen = policy.deep_list(many, followed, T0)
    assert len(chosen) == policy.DEEP_SLOTS and chosen[0].mint == "m029"
    # a market that lost its liquidity while followed is kept: losers stay in the sample
    drained = [active(1, real_sol=0)]
    assert policy.deep_list(drained, {"m001": T0}, T0) and not policy.deep_list(drained, {}, T0)


def test_security_is_read_before_a_signal_only_for_watched_markets_and_bounded():
    items = [active(n) for n in range(8)] + [active(9, watched=False)]
    assert len(policy.security_list(items, {}, T0)) == policy.SECURITY_BATCH
    fresh = {f"m{n:03d}": (1, T0 - timedelta(seconds=60)) for n in range(8)}
    assert policy.security_list(items, fresh, T0) == []
    worn = {f"m{n:03d}": (policy.READINGS_PER_MARKET, T0 - timedelta(hours=1)) for n in range(8)}
    assert policy.security_list(items, worn, T0) == []


def test_screens_keep_a_comparison_share_and_never_look_at_prices():
    def candidate(n: int, **change: Any) -> policy.Candidate:
        values: dict[str, Any] = {
            "mint": f"m{n:03d}",
            "curve": f"c{n:03d}",
            "kind": "UNKNOWN",
            "state": "CANDIDATE",
            "first_seen_at": T0 - timedelta(seconds=120 + n),
            "last_trade_at": None,
        }
        return policy.Candidate(**{**values, **change})

    found = [candidate(n) for n in range(400)]
    chosen = policy.screen_list(found, ["m399"], T0)
    assert len(chosen) == policy.SCREEN_SIZE and chosen[0].mint == "m399"
    newest = {f"m{n:03d}" for n in range(policy.SCREEN_SIZE)}
    assert len({c.mint for c in chosen} - newest) >= policy.SCREEN_COMPARISON // 2
    assert policy.classify(None, present=False) == policy.ABSENT
    curves = {
        policy.LIVE: curve_account(),
        policy.THIN: curve_account(SOL // 2),
        policy.MAYHEM: curve_account(mayhem=True),
        policy.COMPLETE: curve_account(complete=True),
    }
    for wanted, account in curves.items():
        assert policy.classify(security.curve_of(account), present=True) == wanted


def test_fresh_slots_prefer_screened_markets_and_nothing_changes_without_screens():
    fresh = [
        market(key(f"observe-fresh-{n}", on_curve=False), seen=timedelta(minutes=2 + n))
        for n in range(4)
    ]
    resting = market(key("observe-rest", on_curve=False), state="RESTING", new_traders=1)
    options: dict[str, Any] = {"watching": {}, "slots": 2, "now": T0, "started": 0}
    plain = dc.pick([*fresh, resting], **options)
    assert plain == dc.pick([*fresh, resting], **options, screened={})
    assert [reason for _, reason in plain] == ["REWATCH", "FRESH"]
    assert plain[1][0].mint == fresh[0].mint
    seen = {fresh[0].mint: policy.THIN, fresh[3].mint: policy.LIVE}
    changed = dc.pick([*fresh, resting], **options, screened=seen)
    assert changed[0] == plain[0]  # the rewatch slot never looks at it
    assert changed[1][0].mint == fresh[3].mint


# --- 3 PumpSwap -------------------------------------------------------------------------------


def pool_account(virtual: int = 0, **change: Any) -> dict[str, Any]:
    address = pools.canonical_pool(MINT)
    base = pools.token_account(address, MINT, SPL_TOKEN_PROGRAM)
    quote = pools.token_account(address, WRAPPED_SOL_MINT, SPL_TOKEN_PROGRAM)
    keys = [pools.pool_authority(MINT), MINT, WRAPPED_SOL_MINT, key("lp", on_curve=False), base,
            quote]  # fmt: skip
    keys = [change.get(name, k) for name, k in zip("creator base quote_mint lp bv qv".split(), keys,
                                                   strict=True)]  # fmt: skip
    data = pools.POOL_DISCRIMINATOR + b"\xfe" + struct.pack("<H", 0)
    data += b"".join(decode_fixed(k, 32) for k in keys) + (10**9).to_bytes(8, "little")
    data += decode_fixed(CREATOR, 32) + bytes([change.get("mayhem", 0)]) + b"\x00"
    data += virtual.to_bytes(16, "little", signed=True)
    return {
        "owner": "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
        "lamports": 1,
        "data": base64.b64encode(data).decode(),
    }


def fee_config() -> dict[str, Any]:
    tiers = [(0, 2, 93, 30), (420 * SOL, 20, 5, 95)]
    data = pools.FEE_CONFIG_DISCRIMINATOR + bytes(1 + 32 + 24) + struct.pack("<I", len(tiers))
    data += b"".join(a.to_bytes(16, "little") + struct.pack("<3Q", *rest) for a, *rest in tiers)
    return {"owner": pools.FEE_PROGRAM, "lamports": 1, "data": base64.b64encode(data).decode()}


def test_the_virtual_quote_counts_for_the_price_but_is_never_paid_out():
    address = pools.canonical_pool(MINT)
    pool = pools.decode_pool(address, security.raw(pool_account(-3 * SOL)) or b"")
    assert pools.supported(pool, MINT) is None and pool.virtual_quote == -3 * SOL
    state = pools.PoolState(5, 80 * SOL, 200 * 10**12, pool.virtual_quote)
    assert state.quote == 77 * SOL
    tokens = 10**12
    assert pools.sell_quote(state, tokens) == 77 * SOL * tokens // (201 * 10**12)
    bought = pools.buy_quote(state, tokens)
    assert bought is not None and bought >= 77 * SOL * tokens // (199 * 10**12)
    priced = pools.as_curve_state(state, 95, 30, "POOL_STATE")
    assert (priced.vq, priced.rq) == (77 * SOL, 80 * SOL)


def test_foreign_or_special_pools_are_not_priced():
    address = pools.canonical_pool(MINT)
    for change, reason in (
        ({"base": key("other", on_curve=False)}, "POOL_OF_ANOTHER_TOKEN"),
        ({"quote_mint": key("usd", on_curve=False)}, "QUOTE_NOT_WRAPPED_SOL"),
        ({"creator": CREATOR}, "NOT_THE_CANONICAL_POOL"),
        ({"mayhem": 1}, "MAYHEM_POOL"),
    ):
        pool = pools.decode_pool(address, security.raw(pool_account(**change)) or b"")
        assert pools.supported(pool, MINT) == reason
    with pytest.raises(pools.PoolUnsupported):
        pools.decode_pool(address, bytes(400))
    tiers = pools.decode_fee_tiers(security.raw(fee_config()) or b"")
    assert pools.tier_for(tiers, 400 * SOL, SUPPLY, SUPPLY) == tiers[0]
    assert pools.tier_for(tiers, 420 * SOL, SUPPLY, SUPPLY) == tiers[1]


# --- 4 the account stream over a fake socket --------------------------------------------------


class Socket:
    """Confirms every accountSubscribe, then plays a script of frames and pauses."""

    def __init__(self, script: Sequence[Any], clock: Any) -> None:
        self.script, self.clock = list(script), clock
        self.inbox: list[str] = []
        self.numbers: dict[str, int] = {}
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, text: str) -> None:
        message = json.loads(text)
        self.sent.append(message)
        if message["method"] == "accountSubscribe":
            number = 100 + len(self.numbers)
            self.numbers[message["params"][0]] = number
            self.inbox.append(json.dumps({"id": message["id"], "result": number}))

    async def recv(self) -> str:
        await asyncio.sleep(0)
        if self.inbox:
            return self.inbox.pop(0)
        if not self.script:
            raise WsClosed("closed by peer")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, int | float):
            self.clock.move(seconds=item)
            raise TimeoutError
        address, slot, account = item
        return json.dumps(
            {
                "method": "accountNotification",
                "params": {
                    "subscription": self.numbers[address],
                    "result": {
                        "context": {"slot": slot},
                        "value": {**account, "data": [account["data"], "base64"]},
                    },
                },
            }
        )

    async def close(self) -> None:
        self.closed = True


class RecordingPlan:
    def __init__(self, targets: Sequence[states.Target], *, allow: bool = True) -> None:
        self.wanted, self.allow = list(targets), allow
        self.reserved: list[int] = []
        self.settled: list[tuple[int, str]] = []
        self.written: list[ob.State] = []
        self.watches: list[tuple[Any, Any, str]] = []
        self.migrations: list[str] = []
        self.first: list[ob.State] = []

    async def targets(self, following: Any) -> Sequence[states.Target]:
        return self.wanted

    async def reserve(self, credits: int) -> Any | None:
        self.reserved.append(credits)
        return object() if self.allow else None

    async def settle(self, handle: Any, *, received: int, outcome: str) -> None:
        self.settled.append((received, outcome))

    async def initial(self, started: Sequence[states.Target]) -> Sequence[ob.State]:
        found, self.first = self.first, []
        return found

    async def write(self, found: Sequence[ob.State]) -> None:
        self.written += found

    async def ended(self, follow: states.Follow, end: Any, reason: str) -> None:
        self.watches.append((follow.confirmed_at, end, reason))

    async def migrated(self, target: states.Target) -> None:
        self.migrations.append(target.mint)


def curve_target() -> states.Target:
    return states.Target(MINT, ob.CURVE, "DEEP", (("curve", CURVE),))


class Ticks:
    """A clock and its monotonic twin, moved by the script."""

    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> Any:
        return self.now

    def move(self, *, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def monotonic(self) -> float:
        return (self.now - T0).total_seconds()


async def stream(
    plan: RecordingPlan, script: Sequence[Any], **options: Any
) -> tuple[states.StateWatcher, Ticks, str]:
    clock = Ticks()
    watcher = states.StateWatcher(
        plan,
        port=FakePort([Socket(script, clock)]),
        url=lambda: "wss://fixture.invalid/",
        stop=asyncio.Event(),
        clock=clock,
        monotonic=clock.monotonic,
        **options,
    )
    return watcher, clock, await watcher.session()


async def test_every_state_is_kept_and_silence_is_proven_only_while_the_socket_lived():
    plan = RecordingPlan([curve_target()])
    script = [
        (CURVE, 11, curve_account(5 * SOL)),
        *[10] * 3,
        (CURVE, 12, curve_account(6 * SOL)),
        *[10] * 9,
        WsClosed("gone"),
    ]
    _, clock, outcome = await stream(plan, script)
    assert outcome.startswith("DISCONNECTED")
    assert [(s.slot, s.quote_real) for s in plan.written] == [(11, 5 * SOL), (12, 6 * SOL)]
    ((start, end, reason),) = plan.watches
    assert start == T0 and reason.startswith("CONNECTION_ENDED")
    # 90 quiet seconds were ticks on an open socket: proven up to one ping back
    assert end == clock.now - timedelta(seconds=states.PING_PROOF_SECONDS)
    assert plan.reserved == [policy.session_credits()] == [11]
    assert plan.settled[0][1] == outcome


async def test_a_socket_that_dies_right_after_a_frame_proves_only_that_frame():
    plan = RecordingPlan([curve_target()])
    script = [10, (CURVE, 11, curve_account()), WsClosed("x")]
    _, clock, _ = await stream(plan, script)
    assert plan.watches[0][1] == clock.now == T0 + timedelta(seconds=10)


async def test_an_unreadable_change_ends_the_proof_at_that_moment():
    plan = RecordingPlan([curve_target()])
    broken = {"owner": PUMP_FUN_PROGRAM, "data": base64.b64encode(b"nonsense").decode()}
    script = [(CURVE, 11, curve_account()), 10, (CURVE, 12, broken), 10, 10, WsClosed("x")]
    watcher, _, _ = await stream(plan, script)
    assert watcher.errors["CURVE_UNREADABLE"] == 1
    assert plan.watches[0][1] <= T0 + timedelta(seconds=10)
    assert plan.watches[0][2] == "UNREADABLE"


async def test_the_byte_reservation_is_never_exceeded_and_a_refusal_opens_nothing():
    plan = RecordingPlan([curve_target()])
    script = [(CURVE, n, curve_account(n * SOL)) for n in range(1, 80)]
    watcher, _, outcome = await stream(plan, script, session_bytes=states.FRAME_MARGIN + 5_000)
    assert outcome == "SESSION_BYTES"
    assert watcher.received <= states.FRAME_MARGIN + 5_000
    refused = RecordingPlan([curve_target()], allow=False)
    watcher, _, outcome = await stream(refused, script)
    assert outcome == "BUDGET" and watcher.sessions == 0 and not refused.settled


async def test_a_completed_curve_is_reported_as_migrated_once():
    plan = RecordingPlan([curve_target()])
    script = [(CURVE, 11, curve_account(85 * SOL, complete=True)), 6, WsClosed("x")]
    await stream(plan, script)
    assert plan.migrations == [MINT] and plan.watches[0][2] == "MIGRATED"


async def test_pool_accounts_of_one_slot_become_one_state():
    address = pools.canonical_pool(MINT)
    pool = pools.decode_pool(address, security.raw(pool_account(2 * SOL)) or b"")
    accounts = (("pool", pool.address), ("base", pool.base_vault), ("quote", pool.quote_vault))
    plan = RecordingPlan([states.Target(MINT, ob.AMM, "FOLLOW_UP", accounts, pool)])
    script = [
        (pool.address, 20, pool_account(2 * SOL)),
        (pool.base_vault, 20, token_account(address, 200 * 10**12)),
        (pool.quote_vault, 20, token_account(address, 80 * SOL, WRAPPED_SOL_MINT)),
        2,
        (pool.base_vault, 21, token_account(address, 190 * 10**12)),
        (pool.quote_vault, 21, token_account(address, 84 * SOL, WRAPPED_SOL_MINT)),
        2,
        WsClosed("x"),
    ]
    await stream(plan, script)
    assert [(s.slot, s.quote_effective, s.base_effective, s.quote_real) for s in plan.written] == [
        (20, 82 * SOL, 200 * 10**12, 80 * SOL),
        (21, 86 * SOL, 190 * 10**12, 84 * SOL),
    ]


async def test_a_state_that_was_not_stored_is_no_silence():
    class Failing(RecordingPlan):
        fails = 99

        async def write(self, found: Sequence[ob.State]) -> None:
            self.fails -= 1
            if self.fails >= 0:
                raise RuntimeError("deadlock detected")
            await super().write(found)

    script = [(CURVE, 11, curve_account(5 * SOL)), *[10] * 6, WsClosed("x")]
    plan = Failing([curve_target()])
    watcher, _, outcome = await stream(plan, script)
    assert outcome == "DISCONNECTED:RuntimeError" and not plan.written
    ((_, end, _),) = plan.watches
    assert end == T0  # the proof ends before the first lost state
    assert watcher.errors["WRITE_FAILED"] >= 1 and watcher.buffer == []
    # A write that works the second time loses nothing.
    plan = Failing([curve_target()])
    plan.fails = 1
    await stream(plan, script)
    assert [s.slot for s in plan.written] == [11]


async def test_a_vault_that_moves_before_the_first_read_does_not_freeze_the_pool():
    address = pools.canonical_pool(MINT)
    pool = pools.decode_pool(address, security.raw(pool_account(2 * SOL)) or b"")
    accounts = (("pool", pool.address), ("base", pool.base_vault), ("quote", pool.quote_vault))
    plan = RecordingPlan([states.Target(MINT, ob.AMM, "FOLLOW_UP", accounts, pool)])
    read = pools.PoolState(20, 80 * SOL, 200 * 10**12, 2 * SOL)
    plan.first = []

    async def initial(started: Sequence[states.Target]) -> Sequence[ob.State]:
        return [ob.amm_state(MINT, read, known_at=T0 + timedelta(seconds=6), basis="READ")]

    plan.initial = initial  # type: ignore[method-assign]
    script: list[Any] = [
        (pool.quote_vault, 19, token_account(address, 79 * SOL, WRAPPED_SOL_MINT)),
        6,
    ]
    for n in range(1, 4):  # swaps move the vaults; the pool account itself never reports
        script += [
            (pool.base_vault, 20 + n, token_account(address, (200 - n) * 10**12)),
            (pool.quote_vault, 20 + n, token_account(address, (80 + n) * SOL, WRAPPED_SOL_MINT)),
            2,
        ]
    await stream(plan, [*script, WsClosed("x")])
    assert [(s.slot, s.quote_effective) for s in plan.written] == [
        (20, 82 * SOL),
        (21, 83 * SOL),
        (22, 84 * SOL),
        (23, 85 * SOL),
    ]


async def test_a_market_that_migrated_between_two_connections_is_noticed_by_the_first_read():
    plan = RecordingPlan([curve_target()])
    facts = security.curve_of(curve_account(85 * SOL, complete=True))
    assert facts is not None
    plan.first = [ob.curve_state(MINT, facts, slot=30, known_at=T0, basis="READ")]
    await stream(plan, [6, 6, 6, WsClosed("x")])
    assert plan.migrations == [MINT] and plan.watches[0][2] == "MIGRATED"


async def test_one_market_never_takes_the_day_over_several_connections(monkeypatch):
    monkeypatch.setattr(policy, "MARKET_BYTES", 6_000)
    plan, clock = RecordingPlan([curve_target()]), Ticks()
    storm = [(CURVE, n, curve_account(n * SOL)) for n in range(1, 80)]
    watcher = states.StateWatcher(
        plan,
        port=FakePort([Socket(storm, clock) for _ in range(9)]),
        url=lambda: "wss://fixture.invalid/",
        stop=asyncio.Event(),
        clock=clock,
        monotonic=clock.monotonic,
        session_bytes=states.FRAME_MARGIN + 4_000,
    )
    outcomes = [await watcher.session() for _ in range(5)]
    assert outcomes[:2] == ["SESSION_BYTES", "SESSION_BYTES"]
    assert outcomes[2:] == ["NOTHING_TO_FOLLOW"] * 3
    assert len(plan.reserved) == 2  # nothing is reserved for a market that had its share
    clock.move(seconds=25 * 3_600)
    assert await watcher.session() == "SESSION_BYTES"


async def test_a_market_is_followed_for_three_hours_however_often_the_connection_changed():
    plan, clock = RecordingPlan([curve_target()]), Ticks()
    watcher = states.StateWatcher(
        plan,
        port=FakePort([Socket([10, WsClosed("x")], clock) for _ in range(9)]),
        url=lambda: "wss://fixture.invalid/",
        stop=asyncio.Event(),
        clock=clock,
        monotonic=clock.monotonic,
    )
    await watcher.session()
    clock.move(seconds=policy.DEEP_MAX_SECONDS - 60)
    assert (await watcher.session()).startswith("DISCONNECTED")
    clock.move(seconds=120)
    assert await watcher.session() == "NOTHING_TO_FOLLOW" and len(plan.reserved) == 2


async def test_two_loops_share_the_port_without_disturbing_each_other():
    class OnePort(FakeReads):
        """Like the live port: one armed request at a time."""

        armed: str | None = None

        def arm(self, method: str) -> None:
            if self.armed is not None:
                raise RuntimeError("UnbudgetedAttempt")
            self.armed = method

        async def account_data(self, addresses: Sequence[str]) -> dict[str, Any]:
            await asyncio.sleep(0.01)
            self.armed = None
            return await super().account_data(addresses)

    class Gate:
        async def reserve(self, method: str, credits: int) -> Any:
            return object()

        async def settle(self, handle: Any, *, sent: bool, outcome: str) -> None:
            pass

    port = OnePort({})

    async def connect() -> Any:
        return port, None

    found = reader.Reader(connect)
    gate: Any = Gate()
    answers = await asyncio.gather(*(found.accounts(gate, [CURVE]) for _ in range(4)))
    assert all(a is not None for a in answers) and port.attempts == 4
    assert found.ready() and found.failures == 0


# --- 5 switches and budgets -------------------------------------------------------------------


async def test_the_switches_need_an_operator_stay_inside_the_cap_and_open_an_epoch(wallet_sessions):
    with pytest.raises(operate.ActivationRefused, match="OPERATOR"):
        await operate.switch(wallet_sessions, "security", enabled=True, operator=" ", now=T0)
    with pytest.raises(operate.ActivationRefused, match="DAY_CREDITS"):
        await operate.switch(
            wallet_sessions, "security", enabled=True, operator="op", now=T0, day_credits=101
        )
    assert operate.day_limit(await operate.activation(wallet_sessions), "security") == 0
    on = await operate.switch(wallet_sessions, "security", enabled=True, operator="op", now=T0)
    assert operate.day_limit(on, "security") == 100 and operate.day_limit(on, "observation") == 0
    # another policy than the approved one observes nothing
    changed = {**on, "security": {**on["security"], "policy": "wi-observe-1:other"}}
    assert operate.day_limit(changed, "security") == 0
    off = await operate.switch(
        wallet_sessions, "security", enabled=False, operator="op", now=T0 + timedelta(hours=1)
    )
    assert operate.day_limit(off, "security") == 0
    async with wallet_sessions() as session:
        assert [e["enabled"] for e in await operate.epochs(session)] == [True, False]


async def test_the_security_day_is_capped_paced_and_survives_a_restart(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    limit = [100]

    async def fill(gate: DayGate) -> int:
        taken = 0
        while (handle := await gate.reserve("getTokenLargestAccounts", 1)) is not None:
            await gate.settle(handle, sent=True, outcome="OK")
            taken += 1
        return taken

    first = DayGate(controller, "security", lambda: limit[0])
    assert await fill(first) == policy.paced(100, rig.clock()) == 54  # 10:00 UTC, 3 h ahead
    assert first.refusal == "PACED"
    # its approval is no series: the operation could start beside it
    assert await es.series_in_force(rig.budget, other_than="RH_WALLET_ENRICHMENT_SERIES_04") == [
        SERIES
    ]
    await first.close()
    closed = await rig.budget.approval(first.day_id(rig.clock()))
    assert closed is not None and closed["state"] == ApprovalState.CONSUMED
    rig.clock.move(seconds=11 * 3_600)
    second = DayGate(controller, "security", lambda: limit[0])
    assert await fill(second) == 46 and second.refusal == "DAY_LIMIT"  # 100 a day, not 200
    limit[0] = 0
    assert await second.reserve("getMultipleAccounts", 1) is None
    assert second.refusal == "NOT_ACTIVATED"
    limit[0] = 100
    await rig.budget.finish(SERIES, actor="operator", state=ApprovalState.REVOKED)
    rig.clock.move(seconds=6 * 3_600)  # a new day, but the operation is revoked
    assert await second.reserve("getMultipleAccounts", 1) is None
    assert second.refusal == "SERIES_REVOKED"


# --- 6 the observer ---------------------------------------------------------------------------


class FakeReads:
    """The account port: answers from a dict, counts, or fails."""

    def __init__(self, accounts: dict[str, Any], failure: Exception | None = None) -> None:
        self.by_address, self.failure = accounts, failure
        self.attempts = 0
        self.calls: list[tuple[str, Any]] = []

    def arm(self, method: str) -> None:
        self.armed = method

    async def account_data(self, addresses: Sequence[str]) -> dict[str, Any]:
        self.attempts += 1
        self.calls.append(("accounts", list(addresses)))
        if self.failure is not None:
            raise self.failure
        return {"slot": 950, "accounts": [self.by_address.get(a) for a in addresses]}

    async def token_largest_accounts(self, mint: str) -> dict[str, Any]:
        self.attempts += 1
        self.calls.append(("largest", mint))
        if self.failure is not None:
            raise self.failure
        return largest()


async def observed_market(sessions: Any, *, at: Any = T0) -> None:
    async with sessions.begin() as session:
        await dc.upsert_market(
            session, mint=MINT, source="TEST", now=at - timedelta(minutes=5), fixture=True
        )


async def observer(
    tmp_path: Any, sessions: Any, ledger_db: Any, port: FakeReads, *parts: str
) -> tuple[service.Observer, Any]:
    rig = await continuous_rig(tmp_path, sessions, ledger_db, discovery_day_credits=480)
    controller = continuous_controller(rig)
    await controller._series()
    controller._stop_event = asyncio.Event()
    controller.discovery_status = SimpleNamespace(watching=[MINT])

    async def connect() -> Any:
        return port, None

    monotonic = lambda: (rig.clock() - T0).total_seconds()  # noqa: E731
    found = service.Observer(
        controller,
        reader.Reader(connect, monotonic=monotonic),
        ws=FakePort([]),
        url=lambda: "wss://fixture.invalid/",
    )
    for part in parts:
        await operate.switch(sessions, part, enabled=True, operator="op", now=rig.clock())
    await found.refresh()
    return found, rig


async def screen(sessions: Any, now: Any) -> None:
    async with sessions.begin() as session:
        await ob.add_screen(
            session, MINT, now=now, slot=1, result=policy.LIVE, quote_real=5 * SOL, fixture=True
        )


async def test_a_watched_market_is_read_once_and_stored_with_its_time(
    tmp_path, wallet_sessions, ledger_db
):
    port = FakeReads(accounts_of())
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "security")
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    assert await found.security_pass() == 1, found.gates["security"].refusal
    (row,) = await rows(wallet_sessions, t.market_security)
    assert row.verdict == "PASS" and row.source_key == f"observe:{SERIES}"
    assert [c[0] for c in port.calls] == ["largest", "accounts"]
    assert await found.security_pass() == 0 and len(port.calls) == 2  # still valid
    assert found.gates["security"].used == 2
    async with wallet_sessions() as session:
        days = await research_runner.get_state(session, "observe_days")
    (day,) = days.values()
    assert day == {"security_reserved": 2, "security_readings": 1}


async def test_a_round_that_cannot_be_paid_in_full_is_not_started(
    tmp_path, wallet_sessions, ledger_db, monkeypatch
):
    port = FakeReads(accounts_of())
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "security")
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    gate = found.gates["security"]
    allowed = [1]
    monkeypatch.setattr(policy, "paced", lambda day, now: allowed[0])
    assert await found.security_pass() == 0
    assert port.calls == [] and gate.used == 0 and gate.refusal == "PACED"
    allowed[0] = 2
    assert await found.security_pass() == 1 and gate.used == 2
    (row,) = await rows(wallet_sessions, t.market_security)
    assert row.verdict == "PASS"


async def test_an_interval_begins_with_its_first_known_state(tmp_path, wallet_sessions, ledger_db):
    port = FakeReads({})
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "observation")
    at = rig.clock()
    follow = states.Follow(curve_target(), at)
    follow.confirmed_at = at
    await found.ended(follow, at + timedelta(minutes=5), "HORIZON")
    assert await rows(wallet_sessions, t.state_watches) == []  # no state: nothing is known
    follow.first_at = at + timedelta(seconds=40)
    await found.ended(follow, at + timedelta(minutes=5), "HORIZON")
    (row,) = await rows(wallet_sessions, t.state_watches)
    assert ob.utc(row.subscribed_at) == at + timedelta(seconds=40)


async def test_a_failed_read_pauses_and_a_half_reading_is_never_a_pass(
    tmp_path, wallet_sessions, ledger_db
):
    port = FakeReads(accounts_of(), RuntimeError("boom"))
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "security")
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    with pytest.raises(reader.ReadFailed):
        await found.security_pass()
    assert not found.reader.ready() and await found.security_pass() == 0
    assert port.attempts == 1  # no retry storm
    rig.clock.move(seconds=policy.RETRY_SECONDS[0])
    await screen(wallet_sessions, rig.clock())

    class HalfPort(FakeReads):
        async def account_data(self, addresses: Sequence[str]) -> dict[str, Any]:
            self.attempts += 1
            raise RuntimeError("second request failed")

    half = HalfPort(accounts_of())

    async def connect() -> Any:
        return half, None

    found.reader._connect = connect
    assert await found.security_pass() == 1
    (row,) = await rows(wallet_sessions, t.market_security)
    assert row.verdict == "UNKNOWN"


async def test_a_migrated_market_gets_its_pool_with_fees_and_a_first_state(
    tmp_path, wallet_sessions, ledger_db
):
    address = pools.canonical_pool(MINT)
    accounts = {
        address: pool_account(2 * SOL),
        MINT: mint_account(),
        pools.FEE_CONFIG: fee_config(),
        pools.token_account(address, MINT, SPL_TOKEN_PROGRAM): token_account(address, 2 * 10**14),
        pools.token_account(address, WRAPPED_SOL_MINT, SPL_TOKEN_PROGRAM): token_account(
            address, 80 * SOL, WRAPPED_SOL_MINT
        ),
    }
    port = FakeReads({})
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "observation")
    async with wallet_sessions.begin() as session:
        await ob.note_migration(session, MINT, CURVE, rig.clock(), fixture=True)
    rig.clock.move(seconds=120)
    assert await found.pool_pass() == 1
    (row,) = await rows(wallet_sessions, t.market_pools)
    assert row.status == pools.UNKNOWN and row.next_read_at is not None  # not there yet
    port.by_address = accounts
    rig.clock.move(seconds=120)
    assert await found.pool_pass() == 1
    (row,) = await rows(wallet_sessions, t.market_pools)
    assert row.status == pools.VERIFIED and row.pool == address and row.next_read_at is None
    assert row.facts["tiers"][1] == [420 * SOL, 20, 5, 95] and row.facts["supply"] == str(SUPPLY)
    (state,) = await rows(wallet_sessions, t.market_states)
    assert (int(state.quote_effective), int(state.quote_real)) == (82 * SOL, 80 * SOL)
    assert await found.pool_pass() == 0


def unusable(code: str = "ACCOUNT_TOO_LARGE:2:9000") -> Exception:
    error = ProviderUnavailable(code)
    error.outcome = "SENT_ANSWER_REFUSED"  # type: ignore[attr-defined]
    return error


async def test_a_pool_that_cannot_be_read_holds_back_nothing_but_itself(
    tmp_path, wallet_sessions, ledger_db
):
    """2026-12-28: one unusable answer stopped the security readings and the screens."""
    port = FakeReads(accounts_of(), unusable())
    found, rig = await observer(
        tmp_path, wallet_sessions, ledger_db, port, "observation", "security"
    )
    async with wallet_sessions.begin() as session:
        await ob.note_migration(session, OTHER, CURVE, rig.clock(), fixture=True)
    await found.pool_pass()
    (row,) = await rows(wallet_sessions, t.market_pools)
    assert row.attempts == 1 and row.facts["reason"] == "NOT_READABLE:ACCOUNT_TOO_LARGE:2:9000"
    assert ob.utc(row.next_read_at) == rig.clock() + timedelta(seconds=service.POOL_RETRY[0])
    assert await found.pool_pass() == 0 and port.attempts == 1  # not before its time
    assert found.reader.ready()
    port.failure = None
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    assert await found.security_pass() == 1
    rig.clock.move(seconds=policy.SCREEN_SECONDS)
    assert await found.screen_pass() == 1


async def test_an_unusable_security_answer_is_not_asked_for_again_at_once(
    tmp_path, wallet_sessions, ledger_db
):
    port = FakeReads(accounts_of(), unusable("HOLDERS_MALFORMED"))
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "security")
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    for _ in range(3):
        assert await found.security_pass() == 0
    assert port.attempts == 1 and found.gates["security"].used == 1
    rig.clock.move(seconds=policy.SCREEN_SECONDS + 1)
    port.failure = None
    assert await found.security_pass() == 1


async def test_a_migrated_market_gives_its_place_on_the_curve_back(
    tmp_path, wallet_sessions, ledger_db
):
    port = FakeReads(accounts_of())
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port, "observation")
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    assert [x.venue for x in await found.targets({})] == [ob.CURVE]
    async with wallet_sessions.begin() as session:
        await ob.note_migration(session, MINT, CURVE, rig.clock(), fixture=True)
    assert await found.targets({}) == []


async def test_the_account_port_takes_a_fee_configuration_and_names_what_is_too_large():
    def answer(size: int) -> dict[str, Any]:
        item = {"owner": pools.FEE_PROGRAM, "lamports": 1, "data": ["A" * size, "base64"]}
        return {"context": {"slot": 7}, "value": [None, item]}

    port: Any = object.__new__(HeliusProviderPort)
    port._highest_slot, result = 0, answer(20_000)

    async def rpc(call: Any) -> Any:
        return result

    port._rpc = rpc
    found = await port.account_data([MINT, pools.FEE_CONFIG])
    assert len(found["accounts"][1]["data"]) == 20_000
    result = answer(MAX_ACCOUNT_DATA_CHARS + 1)
    with pytest.raises(ProviderUnavailable, match=f"ACCOUNT_TOO_LARGE:1:{65_537}"):
        await port.account_data([MINT, pools.FEE_CONFIG])


async def test_while_off_the_observation_reads_reserves_and_changes_nothing(
    tmp_path, wallet_sessions, ledger_db
):
    port = FakeReads(accounts_of())
    found, rig = await observer(tmp_path, wallet_sessions, ledger_db, port)
    await observed_market(wallet_sessions, at=rig.clock())
    await screen(wallet_sessions, rig.clock())
    assert await found.security_pass() == await found.screen_pass() == await found.pool_pass() == 0
    assert await found.targets({}) == [] and port.calls == []
    assert await service.screened_markets(found.controller, rig.clock()) == {}
    status = await rig.budget.status()
    assert not [c for c in status["counters"] if c["kind"] == "CONSUMER_DAY" and c["reserved_used"]]
    async with wallet_sessions() as session:
        assert not await session.scalar(select(func.count()).select_from(t.market_security))


async def test_an_observation_fault_is_isolated_from_the_operation(
    tmp_path, wallet_sessions, ledger_db
):
    rig = await continuous_rig(tmp_path, wallet_sessions, ledger_db)

    async def broken(controller: Any) -> None:
        raise RuntimeError("observation down")

    controller = continuous_controller(rig, observation=broken)
    stop_after(rig, 3)
    assert await controller.run() == 0 and controller.state == "STOPPED"
    lines = (rig.directory / "journal.jsonl").read_text().splitlines()
    assert any("OBSERVATION_FAULT" in line for line in lines)


async def test_concurrent_day_counters_add_up(wallet_sessions):
    async with wallet_sessions.begin() as session:
        await session.execute(
            insert(t.research_state).values(key="observe_days", value={}, updated_at=T0)
        )

    async def one() -> None:
        async with wallet_sessions.begin() as session:
            await ob.bump(session, T0, screens=1)

    if wallet_sessions.kw["bind"].dialect.name == "postgresql":
        await asyncio.gather(*(one() for _ in range(5)))
    else:
        for _ in range(5):
            await one()
    async with wallet_sessions() as session:
        days = await research_runner.get_state(session, "observe_days")
    assert days == {T0.date().isoformat(): {"screens": 5}}
