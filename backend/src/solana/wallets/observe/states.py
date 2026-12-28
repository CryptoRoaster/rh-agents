"""Account subscriptions: every state change of a followed market, for about a
thirty-seventh of what its log stream costs.

One `accountSubscribe` on a pump.fun curve reports the reserves after each slot
that changed them. In twelve recorded pilots it reported 2,387 of the 2,387
trade slots that lay inside a subscription, each equal to the trade's own
post-state, 8 ms later at the median. It names no trader, so it proves prices
and silence and never opens a signal. A PumpSwap market needs three accounts
(pool, base vault, quote vault): their changes of one slot form one state.

An interval is proven from its first known state after the acknowledged
subscription to the last moment the connection was known to live: its last
frame, or `PING_PROOF_SECONDS` before the last tick on which it was still open
(the socket's own ping closes a dead connection within that time).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Protocol

from src.solana.accounts import AccountLayoutError, decode_token_account
from src.solana.wallets.discovery import (
    COMMITMENT,
    SUBSCRIBE_TIMEOUT_SECONDS,
    WsConnectionLike,
    WsPortLike,
    _connect_failure,
    _json_object,
)
from src.solana.wallets.observe import policy, pools, security, store

PING_PROOF_SECONDS: Final = 45
TICK_SECONDS: Final = 1.0
SETTLE_SECONDS: Final = 1.5  # a slot's three pool accounts arrive within this
FLUSH_SECONDS: Final = 5.0
PLAN_SECONDS: Final = 5.0
FRAME_MARGIN: Final = 16_000  # stop this far below the reserved bytes
BACKOFF_SECONDS: Final = (15.0, 60.0, 300.0, 900.0)


@dataclass(frozen=True)
class Target:
    """What to follow: a curve, or a verified pool with its two vaults."""

    mint: str
    venue: str
    stage: str
    accounts: tuple[tuple[str, str], ...]  # (role, address)
    pool: pools.Pool | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.mint, self.venue


@dataclass
class Follow:
    target: Target
    since: datetime
    subscriptions: dict[int, str] = field(default_factory=dict)
    refused: bool = False
    confirmed_at: datetime | None = None
    first_at: datetime | None = None  # the first state: from here on all is known
    blind_at: datetime | None = None
    last_frame_at: datetime | None = None
    messages: int = 0
    received: int = 0
    states: int = 0
    complete: bool = False
    # pool accounts: role -> (slot, value) as last seen; the slot not yet emitted
    values: dict[str, tuple[int, int]] = field(default_factory=dict)
    open_slot: int | None = None
    open_since: datetime | None = None
    last: tuple[int, int, int] | None = None  # slot, quote, base of the newest state


class Plan(Protocol):
    async def targets(self, following: Mapping[tuple[str, str], datetime]) -> Sequence[Target]: ...
    async def reserve(self, credits: int) -> Any | None: ...
    async def settle(self, handle: Any, *, received: int, outcome: str) -> None: ...
    async def initial(self, started: Sequence[Target]) -> Sequence[store.State]: ...
    async def write(self, states: Sequence[store.State]) -> None: ...
    async def ended(self, follow: Follow, end: datetime, reason: str) -> None: ...
    async def migrated(self, target: Target) -> None: ...


class StateWatcher:
    """One connection at a time over the markets the plan names."""

    def __init__(
        self,
        plan: Plan,
        *,
        port: WsPortLike,
        url: Callable[[], str],
        stop: asyncio.Event,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
        session_bytes: int = policy.SESSION_BYTES,
        session_seconds: float = policy.SESSION_SECONDS,
    ) -> None:
        self.plan, self.port, self.url, self.stop = plan, port, url, stop
        self.clock, self.monotonic = clock, monotonic
        self.session_bytes, self.session_seconds = session_bytes, session_seconds
        self.follows: dict[tuple[str, str], Follow] = {}
        self.pending: dict[int, tuple[tuple[str, str], str]] = {}
        self.by_subscription: dict[int, tuple[str, str]] = {}
        self.buffer: list[store.State] = []
        # Across connections: when a market was first followed, and its bytes of a UTC day.
        self.begun: dict[tuple[str, str], datetime] = {}
        self.day_bytes: Counter[tuple[str, str]] = Counter()
        self.day: date | None = None
        self.request_id = 0
        self.failures = 0
        self.received = 0
        self.errors: Counter[str] = Counter()
        self.state = "IDLE"
        self.reason: str | None = None
        self.last_state_at: datetime | None = None
        self.sessions = 0

    def document(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "following": sorted(f"{venue}:{mint}" for mint, venue in self.follows),
            "session_bytes": self.received,
            "sessions": self.sessions,
            "last_state_at": None if self.last_state_at is None else self.last_state_at.isoformat(),
            "errors": dict(self.errors),
        }

    # -- requests ---------------------------------------------------------------------

    async def _subscribe(self, connection: WsConnectionLike, target: Target) -> None:
        since = self.begun.setdefault(target.key, self.clock())
        self.follows[target.key] = Follow(target, since)
        for role, address in target.accounts:
            self.request_id += 1
            self.pending[self.request_id] = (target.key, role)
            await connection.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": self.request_id,
                        "method": "accountSubscribe",
                        "params": [address, {"encoding": "base64", "commitment": COMMITMENT}],
                    },
                    separators=(",", ":"),
                )
            )

    async def _unsubscribe(self, connection: WsConnectionLike, follow: Follow) -> None:
        for number in follow.subscriptions:
            self.by_subscription.pop(number, None)
            self.request_id += 1
            await connection.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": self.request_id,
                        "method": "accountUnsubscribe",
                        "params": [number],
                    },
                    separators=(",", ":"),
                )
            )

    # -- messages ---------------------------------------------------------------------

    def on_answer(self, message: Mapping[str, Any], now: datetime) -> None:
        number = message.get("id")
        if not isinstance(number, int) or number not in self.pending:
            return
        key, role = self.pending.pop(number)
        follow = self.follows.get(key)
        result = message.get("result")
        if follow is None:
            return
        if isinstance(result, bool) or not isinstance(result, int):
            self.errors["SUBSCRIBE_REFUSED"] += 1
            follow.refused = True
            return
        follow.subscriptions[result] = role
        self.by_subscription[result] = key
        if len(follow.subscriptions) == len(follow.target.accounts):
            follow.confirmed_at = now

    def on_notification(self, message: Mapping[str, Any], size: int, now: datetime) -> None:
        params = message.get("params")
        number = params.get("subscription") if isinstance(params, Mapping) else None
        key = self.by_subscription.get(number) if isinstance(number, int) else None
        follow = self.follows.get(key) if key is not None else None
        if follow is None or not isinstance(params, Mapping) or not isinstance(number, int):
            return  # late for a market no longer followed
        follow.messages += 1
        follow.received += size
        self.day_bytes[follow.target.key] += size
        follow.last_frame_at = now
        result = params.get("result")
        value = result.get("value") if isinstance(result, Mapping) else None
        context = result.get("context") if isinstance(result, Mapping) else None
        slot = context.get("slot") if isinstance(context, Mapping) else None
        data = value.get("data") if isinstance(value, Mapping) else None
        if (
            not isinstance(value, Mapping)
            or not isinstance(slot, int)
            or not isinstance(data, list)
            or not data
        ):
            self._blind(follow, now, "MALFORMED")
            return
        account = {"owner": value.get("owner"), "data": data[0]}
        role = follow.subscriptions[number]
        if follow.target.venue == store.CURVE:
            self._on_curve(follow, account, slot, now)
        else:
            self._on_pool(follow, role, account, slot, now)

    def _blind(self, follow: Follow, now: datetime, code: str) -> None:
        """From here on the interval proves nothing: a change was not readable."""
        self.errors[code] += 1
        follow.blind_at = follow.blind_at or now

    def _emit(self, follow: Follow, state: store.State) -> None:
        follow.states += 1
        follow.first_at = follow.first_at or state.known_at
        follow.last = (state.slot, state.quote_effective, state.base_effective)
        self.last_state_at = state.known_at
        self.buffer.append(state)

    def _on_curve(
        self, follow: Follow, account: Mapping[str, Any], slot: int, now: datetime
    ) -> None:
        facts = security.curve_of(account)
        if facts is None:
            self._blind(follow, now, "CURVE_UNREADABLE")
            return
        self._emit(
            follow,
            store.curve_state(
                follow.target.mint, facts, slot=slot, known_at=now, basis="NOTIFICATION"
            ),
        )
        follow.complete = follow.complete or facts.complete

    def _on_pool(
        self, follow: Follow, role: str, account: Mapping[str, Any], slot: int, now: datetime
    ) -> None:
        payload = security.raw(account)
        assert follow.target.pool is not None
        try:
            if payload is None:
                raise AccountLayoutError("no data")
            if role == "pool":
                value = pools.decode_pool(follow.target.pool.address, payload).virtual_quote
            else:
                value = decode_token_account(payload, str(account["owner"])).amount
        except (AccountLayoutError, ValueError):
            self._blind(follow, now, "POOL_UNREADABLE")
            return
        if follow.open_slot is not None and slot > follow.open_slot:
            self._close_slot(follow, follow.open_since or now)
        follow.values[role] = (slot, value)
        if follow.open_slot is None or slot >= follow.open_slot:
            follow.open_slot, follow.open_since = slot, follow.open_since or now

    def _close_slot(self, follow: Follow, known_at: datetime) -> None:
        """One state from the newest value of each account, once a slot is over."""
        slot, follow.open_slot, follow.open_since = follow.open_slot, None, None
        if slot is None or set(follow.values) != {"pool", "base", "quote"}:
            return
        state = pools.PoolState(
            slot, follow.values["quote"][1], follow.values["base"][1], follow.values["pool"][1]
        )
        if state.quote <= 0 or state.base <= 0:
            self._blind(follow, known_at, "POOL_EMPTY")
            return
        self._emit(
            follow,
            store.amm_state(follow.target.mint, state, known_at=known_at, basis="NOTIFICATION"),
        )

    # -- the loop ----------------------------------------------------------------------

    async def _flush(self) -> None:
        if self.buffer:
            found = list(self.buffer)
            await self.plan.write(found)
            del self.buffer[: len(found)]  # only what was stored

    async def _flush_or_blind(self) -> None:
        """A state that could not be stored is no silence: its interval ends before it."""
        try:
            await self._flush()
        except Exception:  # noqa: BLE001 - the interval is cut, the connection decides itself
            self.errors["WRITE_FAILED"] += 1
            for state in self.buffer:
                follow = self.follows.get((state.mint, state.venue))
                if follow is not None:
                    follow.blind_at = min(follow.blind_at or state.known_at, state.known_at)

    async def _end(
        self, connection: WsConnectionLike | None, follow: Follow, reason: str, alive: datetime
    ) -> None:
        if follow.open_slot is not None:
            self._close_slot(follow, follow.open_since or alive)
        await self._flush_or_blind()
        self.follows.pop(follow.target.key, None)
        if connection is not None:
            with contextlib.suppress(Exception):
                await self._unsubscribe(connection, follow)
        for number in follow.subscriptions:
            self.by_subscription.pop(number, None)
        proof = alive - timedelta(seconds=PING_PROOF_SECONDS)
        end = max(proof, follow.last_frame_at or proof)
        if follow.blind_at is not None:
            end = min(end, follow.blind_at)
        await self.plan.ended(follow, end, reason)
        if follow.complete and follow.target.venue == store.CURVE:
            await self.plan.migrated(follow.target)

    async def _targets(self) -> list[Target]:
        """The plan's markets without those that had their share: `DEEP_MAX_SECONDS`
        since first followed (again after a day), `MARKET_BYTES` of a UTC day.
        Both hold across connections, so one storm never takes the day's credits."""
        now = self.clock()
        if (day := now.astimezone(UTC).date()) != self.day:
            self.day = day
            self.day_bytes.clear()
        for key, since in list(self.begun.items()):
            if now - since > timedelta(hours=24) and key not in self.follows:
                del self.begun[key]

        def open_(target: Target) -> bool:
            since = self.begun.get(target.key)
            return self.day_bytes[target.key] < policy.MARKET_BYTES and (
                target.venue != store.CURVE
                or since is None
                or now - since <= timedelta(seconds=policy.DEEP_MAX_SECONDS)
            )

        following = {k: f.since for k, f in self.follows.items()}
        return [target for target in await self.plan.targets(following) if open_(target)]

    async def _replan(self, connection: WsConnectionLike, now: datetime) -> int:
        """End what is due, start what the plan adds; how many are followed."""
        for follow in list(self.follows.values()):
            reason = (
                "MIGRATED"
                if follow.complete
                else "SUBSCRIBE_REFUSED"
                if follow.refused
                else "UNREADABLE"
                if follow.blind_at is not None
                else "MARKET_BYTES"
                if self.day_bytes[follow.target.key] >= policy.MARKET_BYTES
                else None
            )
            if reason is not None:
                await self._end(connection, follow, reason, now)
        targets = await self._targets()
        wanted = {target.key for target in targets}
        for key, follow in list(self.follows.items()):
            if key not in wanted:
                await self._end(connection, follow, "HORIZON", now)
        started = [target for target in targets if target.key not in self.follows]
        for target in started:
            await self._subscribe(connection, target)
        return len(self.follows)

    async def _read_initial(self) -> None:
        """The state each newly confirmed market stands at; without it a market
        that never moves again would have no state at all."""
        new = [
            f.target
            for f in self.follows.values()
            if f.confirmed_at is not None and f.last is None and not f.refused
        ]
        if not new:
            return
        for state in await self.plan.initial(new):
            follow = self.follows.get((state.mint, state.venue))
            if follow is None or (follow.last is not None and follow.last[0] >= state.slot):
                continue  # a notification was newer
            if follow.target.pool is not None:
                read = {
                    "quote": state.quote_real,
                    "base": state.base_real,
                    "pool": state.quote_effective - state.quote_real,
                }
                for role, value in read.items():  # a notification may have come first
                    if role not in follow.values or follow.values[role][0] < state.slot:
                        follow.values[role] = (state.slot, value)
                if follow.open_slot is not None and follow.open_slot <= state.slot:
                    follow.open_slot, follow.open_since = None, None
            self._emit(follow, state)
            follow.complete = follow.complete or state.complete  # migrated while not connected

    async def session(self) -> str:
        if not await self._targets():
            return "NOTHING_TO_FOLLOW"
        handle = await self.plan.reserve(policy.session_credits(self.session_bytes))
        if handle is None:
            return "BUDGET"
        outcome = "ENDED"
        self.received = 0
        connection: WsConnectionLike | None = None
        alive = self.clock()
        try:
            try:
                connection = await self.port.connect(
                    self.url(), timeout_seconds=SUBSCRIBE_TIMEOUT_SECONDS
                )
            except Exception as error:  # noqa: BLE001 - classified
                outcome = _connect_failure(error)
                return outcome
            self.sessions += 1
            self.state, self.reason = "FOLLOWING", None
            began = flushed = self.monotonic()
            planned = initial = -1e9
            while not self.stop.is_set():
                tick = self.monotonic()
                if tick - planned >= PLAN_SECONDS:
                    planned = tick
                    if await self._replan(connection, self.clock()) == 0:
                        outcome = "NOTHING_TO_FOLLOW"
                        break
                if tick - initial >= PLAN_SECONDS:
                    initial = tick
                    await self._read_initial()
                try:
                    frame = await asyncio.wait_for(connection.recv(), TICK_SECONDS)
                except TimeoutError:
                    frame = None
                now = alive = self.clock()
                if frame is not None:
                    size = len(frame.encode() if isinstance(frame, str) else frame)
                    self.received += size
                    message = _json_object(frame)
                    if message is None:
                        self.errors["FRAME_NOT_JSON"] += 1
                    elif message.get("method") == "accountNotification":
                        self.on_notification(message, size, now)
                    elif "id" in message:
                        self.on_answer(message, now)
                for follow in self.follows.values():
                    if (
                        follow.open_since is not None
                        and (now - follow.open_since).total_seconds() >= SETTLE_SECONDS
                    ):
                        self._close_slot(follow, follow.open_since)
                if self.monotonic() - flushed >= FLUSH_SECONDS:
                    flushed = self.monotonic()
                    await self._flush()
                if self.received >= self.session_bytes - FRAME_MARGIN:
                    outcome = "SESSION_BYTES"
                    break
                if self.monotonic() - began >= self.session_seconds:
                    outcome = "SESSION_TIME"
                    break
            else:
                outcome = "STOPPED"
        except Exception as error:  # noqa: BLE001 - one connection fails alone
            outcome = f"DISCONNECTED:{type(error).__name__}"[:40]
        finally:
            for follow in list(self.follows.values()):
                with contextlib.suppress(Exception):
                    await self._end(None, follow, f"CONNECTION_ENDED:{outcome}"[:40], alive)
            self.follows.clear()
            self.buffer.clear()  # what is left was not stored and is no evidence
            self.by_subscription.clear()
            self.pending.clear()
            if connection is not None:
                with contextlib.suppress(Exception):
                    await connection.close()
            await self.plan.settle(handle, received=self.received, outcome=outcome)
        return outcome

    async def run(self, wait: Callable[[float], Awaitable[None]]) -> None:
        while not self.stop.is_set():
            outcome = await self.session()
            if self.stop.is_set():
                break
            if outcome in ("SESSION_BYTES", "SESSION_TIME", "ENDED"):
                self.failures = 0
                continue
            if outcome in ("NOTHING_TO_FOLLOW", "BUDGET"):
                self.state = "WAITING_FOR_BUDGET" if outcome == "BUDGET" else "IDLE"
                self.reason = outcome
                await wait(30.0)
                continue
            self.failures += 1
            self.errors[outcome[:40]] += 1
            self.state, self.reason = "RECONNECTING", outcome
            await wait(BACKOFF_SECONDS[min(self.failures, len(BACKOFF_SECONDS)) - 1])
        self.state = "STOPPED"
