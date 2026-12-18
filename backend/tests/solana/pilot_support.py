"""SYNTHETIC curves for the stream paper pilot tests: made-up, labelled, never on any chain.

A `Curve` emits pump.fun TradeEvents (the real layout) that chain on their
reserves, as the `logsNotification` a `logsSubscribe` delivers and as the
`getTransaction` answer a control read returns, both for the same signature.
"""

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from src.solana.layouts import PUMP_TRADE, anchor_event_discriminator
from src.solana.live import pilotfeed as pf
from src.solana.live.fixture import encode, key, signature
from src.solana.programs import PUMP_FUN_PROGRAM
from tests.solana.fixture_builder import get_transaction
from tests.solana.test_trade_stream import START, _account, _curve_of

T0 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)
LABEL = "SYNTHETIC - made-up pump.fun-shaped data, never on any chain"
REAL_TOKEN_OFFSET = 279_900_000_000_000


def trade_payload(
    pre: tuple[int, int],
    *,
    mint: str,
    buy: bool,
    amount: int,
    trader: str,
    at: datetime,
    mayhem: bool = False,
) -> tuple[bytes, tuple[int, int]]:
    """One TradeEvent on `pre` (virtual SOL, virtual token): BUY spends
    `amount` lamports into the curve, SELL sells `amount` raw tokens."""
    vs, vt = pre
    if buy:
        sol = amount
        tokens = vt * (sol - 1) // (vs + sol - 1)
        post = (vs + sol, vt - tokens)
    else:
        tokens = amount
        sol = vs * tokens // (vt + tokens)
        post = (vs - sol, vt + tokens)
    fields = {
        "mint": mint,
        "sol_amount": sol,
        "token_amount": tokens,
        "is_buy": buy,
        "user": key(trader),
        "timestamp": int(at.timestamp()),
        "virtual_sol_reserves": post[0],
        "virtual_token_reserves": post[1],
        "real_sol_reserves": post[0] - START[0],
        "real_token_reserves": post[1] - REAL_TOKEN_OFFSET,
        "fee_recipient": key("pilot-fee"),
        "fee_basis_points": 95,
        "fee": -(-sol * 95 // 10_000),
        "creator": key("pilot-creator"),
        "creator_fee_basis_points": 30,
        "creator_fee": -(-sol * 30 // 10_000),
        "track_volume": False,
        "total_unclaimed_tokens": 0,
        "total_claimed_tokens": 0,
        "current_sol_volume": 0,
        "last_update_timestamp": 0,
        "ix_name": "buy" if buy else "sell",
        "mayhem_mode": mayhem,
        "cashback_fee_basis_points": 0,
        "cashback": 0,
        "buyback_fee_basis_points": 0,
        "buyback_fee": 0,
        "shareholders": [],
        "quote_mint": "1" * 32,
        "quote_amount": sol,
        "virtual_quote_reserves": post[0],
        "real_quote_reserves": post[0] - START[0],
        "holder_rewards_bps": 0,
        "holder_rewards": 0,
        "creator_fee_unclaimed": 0,
        "quote_transfer_fee": 0,
        "block0_fee": 0,
    }
    return anchor_event_discriminator("TradeEvent") + encode(PUMP_TRADE, fields), post


def note(label: str, slot: int, payloads: list[bytes]) -> dict[str, Any]:
    logs = [f"Program {PUMP_FUN_PROGRAM} invoke [1]", "Program log: Instruction: Buy"]
    logs += ["Program data: " + base64.b64encode(p).decode() for p in payloads]
    logs += [f"Program {PUMP_FUN_PROGRAM} success"]
    return {
        "context": {"slot": slot},
        "value": {"signature": signature(label), "err": None, "logs": logs},
    }


def transaction(
    label: str, slot: int, payloads: list[bytes], *, curve: str, at: datetime
) -> dict[str, Any]:
    answer = get_transaction(
        label,
        slot=slot,
        block_time=at,
        program=PUMP_FUN_PROGRAM,
        outer_data=bytes(8),
        outer_accounts=[curve],
        payloads=payloads,
        cpi_carrier=False,
    )
    answer["transaction"]["signatures"] = [signature(label)]
    return answer


@dataclass
class Trade:
    label: str
    slot: int
    at: datetime
    payload: bytes
    pre: tuple[int, int]
    post: tuple[int, int]

    @property
    def signature(self) -> str:
        return signature(self.label)

    def note(self) -> dict[str, Any]:
        return note(self.label, self.slot, [self.payload])


@dataclass
class Curve:
    """One synthetic curve: the creation (the creator's first buy), then trades."""

    name: str
    state: tuple[int, int] = START
    slot: int = 1_000
    trades: list[Trade] = field(default_factory=list)

    @property
    def mint(self) -> str:
        return key(f"pilot-mint-{self.name}")

    @property
    def curve(self) -> str:
        return _curve_of(self.mint)

    def trade(
        self,
        at: datetime,
        *,
        buy: bool = True,
        amount: int = 300_000_000,
        trader: str = "a",
        mayhem: bool = False,
        label: str | None = None,
    ) -> Trade:
        payload, post = trade_payload(
            self.state,
            mint=self.mint,
            buy=buy,
            amount=amount,
            trader=f"{self.name}-{trader}",
            at=at,
            mayhem=mayhem,
        )
        self.slot += 3
        made = Trade(
            label or f"{self.name}-t{len(self.trades)}", self.slot, at, payload, self.state, post
        )
        self.state = post
        self.trades.append(made)
        return made

    def creation_answer(self, creation: Trade) -> dict[str, Any]:
        return transaction(
            creation.label, creation.slot, [creation.payload], curve=self.curve, at=creation.at
        )

    def answer(self, trade: Trade) -> dict[str, Any]:
        return transaction(trade.label, trade.slot, [trade.payload], curve=self.curve, at=trade.at)

    def account(self, *, mayhem: bool = False) -> str:
        return _account(self.state, mayhem=mayhem)

    def launch(self, creation: Trade, detected: datetime) -> pf.Launch:
        return pf.Launch(
            mint=self.mint,
            curve=self.curve,
            creation_signature=creation.signature,
            detected_at=detected.isoformat(),
            creator=key(f"{self.name}-creator"),
        )


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


# -- v2: the post-launch path (pool, screen, holders, follow) -------------------------


def _coption(address: str | None) -> bytes:
    from src.solana.address import decode_fixed

    if address is None:
        return bytes(4) + bytes(32)
    return (1).to_bytes(4, "little") + decode_fixed(address, 32)


def mint_account(
    *,
    authority: str | None = None,
    freeze: str | None = None,
    supply: int = 10**15,
    decimals: int = 6,
) -> dict[str, Any]:
    """A SYNTHETIC SPL Token mint account as a screen returns it."""
    from src.solana.programs import SPL_TOKEN_PROGRAM

    data = (
        _coption(authority) + supply.to_bytes(8, "little") + bytes([decimals, 1]) + _coption(freeze)
    )
    return {"owner": SPL_TOKEN_PROGRAM, "lamports": 1, "data": base64.b64encode(data).decode()}


def ata(owner: str, mint: str) -> str:
    """An address `is_associated_token_account_of` recognises (bump 255): the
    test needs recognition, not a spendable account."""
    import hashlib

    from src.solana.accounts import ASSOCIATED_TOKEN_PROGRAM, PDA_MARKER
    from src.solana.address import b58decode, b58encode, decode_fixed
    from src.solana.programs import SPL_TOKEN_PROGRAM

    seeds = decode_fixed(owner, 32) + decode_fixed(SPL_TOKEN_PROGRAM, 32) + decode_fixed(mint, 32)
    digest = hashlib.sha256(
        seeds + bytes([255]) + b58decode(ASSOCIATED_TOKEN_PROGRAM) + PDA_MARKER
    ).digest()
    return b58encode(digest)


def sol_text(lamports: int) -> str:
    return str(lamports / 10**9)


class PostDrive:
    """Feeds one curve along the v2 path, as the live run would: the launch is
    pooled at detection, unseen trades move it, a screen and a holder read
    choose it, and only then are its notifications fed."""

    def __init__(
        self,
        curve: Curve,
        *,
        detected: float = 0.5,
        authority: str | None = None,
        holders: list[tuple[str, int]] | None = None,
        run_seconds: float = 1_800.0,
    ) -> None:
        self.curve = curve
        self.creation = curve.trade(at(-1), trader="creator", label=f"{curve.name}-create")
        self.feed = pf.PilotFeed(started_at=T0, run_seconds=run_seconds)
        self.authority = authority
        self.holders = holders
        launch = curve.launch(self.creation, at(detected))
        self.launch = pf.Launch(**{**vars(launch), "v_sol_at_detection": sol_text(curve.state[0])})
        self.feed.advance(at(detected))
        self.feed.detect(self.launch, at(detected), follow=False, reason="POOLED")
        self.reads: list[pf.ReadRequest] = []
        self.screen_values: dict[str, Any] = {}

    @property
    def followed(self) -> bool:
        follow = self.feed.follows.get(self.curve.mint)
        return follow is not None and follow.released_at is None

    def logs(self, trade: Trade, seconds: float) -> None:
        self.feed.advance(at(seconds))
        if self.followed:  # before the follow (and after it) nothing is streamed
            self.feed.logs(self.curve.mint, trade.note(), at(seconds), seq=self.feed.next_seq())

    def account(self, seconds: float, *, mayhem: bool = False) -> None:
        self.feed.advance(at(seconds))
        if self.followed:
            self.feed.account(
                self.curve.mint,
                self.curve.account(mayhem=mayhem),
                self.curve.slot,
                at(seconds),
                seq=self.feed.next_seq(),
            )

    def _answer(self, request: pf.ReadRequest) -> Any:
        if request.purpose == pf.SCREEN:
            values: list[Any] = []
            for address in request.accounts or ():
                if address == self.curve.mint:
                    values.append(mint_account(authority=self.authority))
                elif address == self.curve.curve:
                    values.append(
                        {"owner": PUMP_FUN_PROGRAM, "lamports": 1, "data": self.curve.account()}
                    )
                else:
                    values.append(self.screen_values.get(address))
            return {"slot": self.curve.slot, "accounts": values}
        if request.purpose == pf.HOLDERS:
            vault = self.curve.state[1] - REAL_TOKEN_OFFSET
            rows = self.holders or [(key(f"holder-{i}"), 10**13) for i in range(12)]
            accounts = [{"address": ata(self.curve.curve, self.curve.mint), "amount": str(vault)}]
            accounts += [{"address": address, "amount": str(amount)} for address, amount in rows]
            accounts.sort(key=lambda item: -int(item["amount"]))
            return {"slot": self.curve.slot, "accounts": accounts[:20]}
        return None

    def policy(self, seconds: float, *, answer_after: float = 0.5) -> None:
        now = at(seconds)
        self.feed.advance(now)
        for mint, reason in self.feed.due_releases(now):
            self.feed.release(mint, reason, now)
        for _ in range(3):
            wanted = self.feed.wanted_reads(now)
            if not wanted:
                break
            for request in wanted:
                self.reads.append(request)
                self.feed.requested(request, now)
                done = now + timedelta(seconds=answer_after)
                self.feed.advance(done)
                answer = self._answer(request)
                outcome = "ANSWERED" if answer is not None else "NOT_FOUND"
                self.feed.read_done(request, outcome, answer, done)
                now = done
        for launch in self.feed.due_follows():
            self.feed.start_follow(launch.mint, now)

    def decisions(self) -> list[dict[str, Any]]:
        return [s for s in self.feed.snapshots if s["grid"] == "DECISION"]
