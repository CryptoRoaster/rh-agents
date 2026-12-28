"""The observation inside the controller: reads and account subscriptions side by side.

A side task like the analytics: it runs only while an operator's activation
stands, uses its own capped approvals (`observe.budget`), and fails alone. It
never touches the discovery's connection, the enrichment windows, the frozen
research rules or an order of any kind.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from src.solana.accounts import AccountLayoutError, decode_mint
from src.solana.programs import SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM, WRAPPED_SOL_MINT
from src.solana.wallets import sql as t
from src.solana.wallets.observe import operate, policy, pools, security, states, store
from src.solana.wallets.observe.budget import DayGate
from src.solana.wallets.observe.reader import AnswerUnusable, Reader, ReadFailed, helius_reader
from src.solana.wallets.store import insert_ignore

if TYPE_CHECKING:
    from src.solana.wallets.discovery import WsPortLike
    from src.solana.wallets.enrichseries import Controller

TICK_SECONDS: Final = 5.0
ACTIVATION_SECONDS: Final = 60.0
POOL_RETRY: Final = (60, 300, 900, 1_800)


class Observer:
    """The plan of `StateWatcher` and the loop of the account reads."""

    def __init__(self, controller: Controller, reader: Reader, *, ws: WsPortLike, url: Any) -> None:
        self.controller = controller
        self.sessions = controller.wallet_sessions
        self.clock, self.fixture = controller.clock, controller.is_fixture
        self.reader = reader
        self.terms: dict[str, Any] = {}
        self._terms_at: datetime | None = None
        self.gates = {
            part: DayGate(controller, part, lambda part=part: operate.day_limit(self.terms, part))  # type: ignore[misc]
            for part in operate.PARTS
        }
        self.source = f"observe:{controller.series_id}"
        self.watcher = states.StateWatcher(
            self, port=ws, url=url, stop=controller.stop_event, clock=self.clock
        )
        self.last_screen: datetime | None = None
        self.last_reading: dict[str, Any] | None = None
        self.put_off: dict[str, datetime] = {}  # mints whose holders were not readable
        self.counts: dict[str, int] = {}

    # -- what is allowed now ------------------------------------------------------------

    async def refresh(self) -> None:
        now = self.clock()
        if (
            self._terms_at is None
            or (now - self._terms_at).total_seconds() >= ACTIVATION_SECONDS
            or now < self._terms_at
        ):
            self.terms = await operate.activation(self.sessions)
            self._terms_at = now

    def enabled(self, part: str) -> bool:
        return operate.day_limit(self.terms, part) > 0

    def watching(self) -> list[str]:
        status = self.controller.discovery_status
        return list(getattr(status, "watching", None) or [])

    def document(self) -> dict[str, Any]:
        def part(name: str) -> dict[str, Any]:
            item = self.terms.get(name) or {}
            return {
                "enabled": self.enabled(name),
                "day_credits": operate.day_limit(self.terms, name),
                "reserved_today": self.gates[name].used,
                "refusal": self.gates[name].refusal,
                "policy_changed": bool(item.get("enabled")) and item.get("policy") != policy.POLICY,
            }

        return {
            "at": self.clock().isoformat(),
            "policy": policy.POLICY,
            "security": {**part("security"), "last_reading": self.last_reading},
            "observation": {
                **part("observation"),
                "last_screen": None if self.last_screen is None else self.last_screen.isoformat(),
                "stream": self.watcher.document(),
            },
            "reads": {"failures": self.reader.failures, "last_error": self.reader.last_error},
        }

    # -- the plan of the state watcher -----------------------------------------------------

    async def targets(
        self, following: Mapping[tuple[str, str], datetime]
    ) -> Sequence[states.Target]:
        await self.refresh()
        if not self.enabled("observation"):
            return []
        now = self.clock()
        watching = self.watching()
        async with self.sessions() as session:
            active = await store.active_markets(session, watching, now, fixture=self.fixture)
            rows = await store.pool_rows(session, now)
        curves = {mint: at for (mint, venue), at in following.items() if venue == store.CURVE}
        found = [
            states.Target(
                m.mint, store.CURVE, "ACTIVE" if m.watched else "DEEP", (("curve", m.curve),)
            )
            for m in policy.deep_list(active, curves, now)
        ]
        verified = [r for r in rows if r.status == pools.VERIFIED and r.facts.get("pool")]
        for row in verified[: policy.POOL_SLOTS]:
            pool = pools.Pool(**row.facts["pool"])
            found.append(
                states.Target(
                    row.mint,
                    store.AMM,
                    "FOLLOW_UP",
                    (
                        ("pool", pool.address),
                        ("base", pool.base_vault),
                        ("quote", pool.quote_vault),
                    ),
                    pool,
                )
            )
        return found

    async def reserve(self, credits: int) -> Any | None:
        handle = await self.gates["observation"].reserve("websocket", credits)
        if handle is not None:
            await self._bump(observe_reserved=credits, sessions=1)
        return handle

    async def settle(self, handle: Any, *, received: int, outcome: str) -> None:
        await self.gates["observation"].settle(handle, sent=True, outcome=outcome)
        await self._bump(observe_bytes=received)

    async def initial(self, started: Sequence[states.Target]) -> Sequence[store.State]:
        if not self.reader.ready():
            return []
        addresses = [address for target in started for _, address in target.accounts]
        try:
            answer = await self.reader.accounts(self.gates["observation"], addresses[:100])
        except ReadFailed:
            return []
        if answer is None:
            return []
        await self._bump(observe_reserved=1)
        now, slot, by_address = self.clock(), int(answer["slot"]), answer["by_address"]
        found = []
        for target in started:
            if target.pool is None:
                facts = security.curve_of(by_address.get(target.accounts[0][1]))
                if facts is not None:
                    found.append(
                        store.curve_state(target.mint, facts, slot=slot, known_at=now, basis="READ")
                    )
                continue
            state = self._pool_state(target.pool, by_address, slot)
            if state is not None:
                found.append(store.amm_state(target.mint, state, known_at=now, basis="READ"))
        return found

    def _pool_state(
        self, pool: pools.Pool, by_address: Mapping[str, Any], slot: int
    ) -> pools.PoolState | None:
        payload = security.raw(by_address.get(pool.address))
        if payload is None:
            return None
        try:
            fresh = pools.decode_pool(pool.address, payload)
        except pools.PoolUnsupported:
            return None
        state, _ = pools.pool_state(
            fresh,
            slot=slot,
            base_vault=self._token(by_address.get(pool.base_vault)),
            quote_vault=self._token(by_address.get(pool.quote_vault)),
        )
        return state

    @staticmethod
    def _token(account: Mapping[str, Any] | None) -> tuple[bytes, str] | None:
        payload = security.raw(account)
        return None if account is None or payload is None else (payload, str(account["owner"]))

    async def write(self, found: Sequence[store.State]) -> None:
        now = self.clock()
        async with self.sessions.begin() as session:
            new = await store.add_states(session, found, self.source, now, fixture=self.fixture)
            await store.bump(session, now, states=new)

    async def ended(self, follow: states.Follow, end: datetime, reason: str) -> None:
        if follow.confirmed_at is None or follow.first_at is None:
            return  # nothing was proven
        start = max(follow.confirmed_at, follow.first_at)
        if end <= start:
            return
        now = self.clock()
        async with self.sessions.begin() as session:
            await store.add_state_watch(
                session,
                mint=follow.target.mint,
                venue=follow.target.venue,
                stage=follow.target.stage,
                source=self.source,
                start=start,
                end=end,
                reason=reason,
                messages=follow.messages,
                received=follow.received,
                states=follow.states,
                now=now,
                fixture=self.fixture,
            )

    async def migrated(self, target: states.Target) -> None:
        now = self.clock()
        async with self.sessions.begin() as session:
            await store.note_migration(
                session, target.mint, target.accounts[0][1], now, fixture=self.fixture
            )

    # -- the reads -----------------------------------------------------------------------

    async def _bump(self, **counts: int) -> None:
        with contextlib.suppress(Exception):  # a counter never stops the observation
            async with self.sessions.begin() as session:
                await store.bump(session, self.clock(), **counts)

    async def security_pass(self) -> int:
        """Readings for the markets a signal could come from now; how many were stored."""
        if not self.enabled("security") or not self.reader.ready():
            return 0
        now, gate = self.clock(), self.gates["security"]
        async with self.sessions() as session:
            active = await store.active_markets(session, self.watching(), now, fixture=self.fixture)
            readings = await store.readings_today(session, [m.mint for m in active], now)
        self.put_off = {m: until for m, until in self.put_off.items() if until > now}
        due = policy.security_list([m for m in active if m.mint not in self.put_off], readings, now)
        if not due:
            return 0
        # One read per market and one for all: a round that cannot be paid in full
        # would only buy incomplete readings.
        due = due[: max(0, await gate.room() - 1)]
        largest: dict[str, Mapping[str, Any]] = {}
        for market in due:
            try:
                answer = await self.reader.largest(gate, market.mint)
            except AnswerUnusable:
                self.put_off[market.mint] = now + timedelta(seconds=policy.SCREEN_SECONDS)
                await self._bump(security_reserved=1)
                continue
            if answer is None:
                break
            await self._bump(security_reserved=1)
            largest[market.mint] = answer
        if not largest:
            return 0
        chosen = [m for m in due if m.mint in largest]
        addresses = [a for m in chosen for a in (m.mint, m.curve)] + [
            str(h["address"])
            for m in chosen
            for h in largest[m.mint]["accounts"][: security.MAX_HOLDERS]
        ]
        try:
            answer = await self.reader.accounts(gate, addresses[:100])
        except ReadFailed:
            answer = None  # the holders were read: an incomplete reading is stored as such
        if answer is not None:
            await self._bump(security_reserved=1)
        known = self.clock()
        async with self.sessions.begin() as session:
            for market in chosen:
                row = security.reading(
                    mint=market.mint,
                    curve_address=market.curve,
                    creator=market.creator,
                    largest=largest[market.mint],
                    accounts=None if answer is None else answer["by_address"],
                    accounts_slot=None if answer is None else int(answer["slot"]),
                    known_at=known,
                    source_key=self.source,
                    risks=await store.creator_risks(session, market.creator),
                    fixture=self.fixture,
                )
                await insert_ignore(session, t.market_security, row, ["evidence_key"])
                self.last_reading = {
                    "mint": market.mint,
                    "at": known.isoformat(),
                    "state": security.state_of(row["verdict"], known, known),
                    "reasons": row["reasons"],
                }
            await store.bump(session, known, security_readings=len(chosen))
        return len(chosen)

    async def screen_pass(self) -> int:
        now = self.clock()
        if not self.enabled("observation") or not self.reader.ready():
            return 0
        if (
            self.last_screen is not None
            and (now - self.last_screen).total_seconds() < policy.SCREEN_SECONDS
        ):
            return 0
        followed = [mint for mint, venue in self.watcher.follows if venue == store.CURVE]
        async with self.sessions() as session:
            found = await store.candidates(session, now, fixture=self.fixture)
        chosen = policy.screen_list(found, followed, now)
        if not chosen:
            return 0
        try:
            answer = await self.reader.accounts(
                self.gates["observation"], [c.curve for c in chosen]
            )
        except AnswerUnusable:
            self.last_screen = now  # the next one is due as if this one had worked
            await self._bump(observe_reserved=1)
            return 0
        if answer is None:
            return 0
        self.last_screen = known = self.clock()
        slot = int(answer["slot"])
        async with self.sessions.begin() as session:
            points: list[store.State] = []
            for candidate in chosen:
                account = answer["by_address"].get(candidate.curve)
                facts = security.curve_of(account)
                await store.add_screen(
                    session,
                    candidate.mint,
                    now=known,
                    slot=slot,
                    result=policy.classify(facts, present=account is not None),
                    quote_real=None if facts is None else facts.real_quote_reserves,
                    fixture=self.fixture,
                )
                if facts is not None and candidate.mint in followed:
                    if facts.complete:  # migrated while no connection saw it
                        self.watcher.follows[candidate.mint, store.CURVE].complete = True
                    points.append(
                        store.curve_state(
                            candidate.mint, facts, slot=slot, known_at=known, basis="READ"
                        )
                    )
            await store.add_states(session, points, self.source, known, fixture=self.fixture)
            await store.prune_screens(session, known)
            await store.bump(session, known, observe_reserved=1, screens=1, screened=len(chosen))
        return len(chosen)

    async def pool_pass(self) -> int:
        """Pools of just migrated markets: which, whether supported, and the state."""
        if not self.enabled("observation") or not self.reader.ready():
            return 0
        now = self.clock()
        async with self.sessions() as session:
            due = [
                r
                for r in await store.pool_rows(session, now)
                if r.next_read_at is not None and store.utc(r.next_read_at) <= now
            ][: policy.POOL_SLOTS]
        for row in due:
            bases = [
                pools.token_account(row.pool, row.mint, program)
                for program in (TOKEN_2022_PROGRAM, SPL_TOKEN_PROGRAM)
            ]
            quote = pools.token_account(row.pool, WRAPPED_SOL_MINT, SPL_TOKEN_PROGRAM)
            try:
                answer = await self.reader.accounts(
                    self.gates["observation"], [row.pool, row.mint, pools.FEE_CONFIG, quote, *bases]
                )
            except AnswerUnusable as unusable:
                await self._bump(observe_reserved=1)
                await self._pool_unread(row, str(unusable))
                continue
            if answer is None:
                return 0
            await self._bump(observe_reserved=1)
            await self._store_pool(row, answer)
        return len(due)

    @staticmethod
    def _pool_again(attempts: int, now: datetime) -> datetime | None:
        if attempts > len(POOL_RETRY):
            return None
        return now + timedelta(seconds=POOL_RETRY[attempts - 1])

    async def _pool_unread(self, row: Any, code: str) -> None:
        now, attempts = self.clock(), int(row.attempts) + 1
        async with self.sessions.begin() as session:
            await store.set_pool(
                session,
                row.mint,
                now,
                attempts=attempts,
                next_read_at=self._pool_again(attempts, now),
                facts={"reason": f"NOT_READABLE:{code}"[:80]},
            )

    async def _store_pool(self, row: Any, answer: Mapping[str, Any]) -> None:
        now, slot, by_address = self.clock(), int(answer["slot"]), answer["by_address"]
        attempts = int(row.attempts) + 1
        payload = security.raw(by_address.get(row.pool))
        again = self._pool_again(attempts, now)
        values: dict[str, Any] = {
            "attempts": attempts,
            "next_read_at": again,
            "status": pools.UNKNOWN,
            "facts": {"reason": "POOL_NOT_FOUND_YET", "slot": slot},
        }
        state: pools.PoolState | None = None
        if payload is not None:
            try:
                pool = pools.decode_pool(row.pool, payload)
                reason = pools.supported(pool, row.mint)
                tiers = pools.decode_fee_tiers(
                    security.raw(by_address.get(pools.FEE_CONFIG)) or b""
                )
                mint = by_address.get(row.mint)
                supply = decode_mint(security.raw(mint) or b"", str((mint or {}).get("owner")))
            except (pools.PoolUnsupported, AccountLayoutError) as error:
                values |= {
                    "status": pools.UNSUPPORTED,
                    "next_read_at": None,
                    "facts": {"reason": str(error)[:80], "slot": slot},
                }
            else:
                status = pools.UNSUPPORTED
                if reason is None:
                    state, status = pools.pool_state(
                        pool,
                        slot=slot,
                        base_vault=self._token(by_address.get(pool.base_vault)),
                        quote_vault=self._token(by_address.get(pool.quote_vault)),
                    )
                values |= {
                    "status": status,
                    "next_read_at": again if status == pools.PARTIAL else None,
                    "base_vault": pool.base_vault,
                    "quote_vault": pool.quote_vault,
                    "quote_mint": pool.quote_mint,
                    "facts": {
                        **pools.facts(pool, tiers, supply.supply_raw),
                        "reason": reason,
                        "slot": slot,
                        "pool": pool.__dict__,
                    },
                }
        async with self.sessions.begin() as session:
            await store.set_pool(session, row.mint, now, **values)
            if state is not None:
                await store.add_states(
                    session,
                    [store.amm_state(row.mint, state, known_at=now, basis="READ")],
                    self.source,
                    now,
                    fixture=self.fixture,
                )

    async def reads(self) -> None:
        """Security first: a reading is worth most before the signal."""
        while not self.controller.stop_event.is_set():
            await self.refresh()
            for work in (self.security_pass, self.pool_pass, self.screen_pass):
                with contextlib.suppress(ReadFailed):  # the reader pauses itself
                    await work()
            self.controller.observe_status = self.document()
            await self.wait(TICK_SECONDS)

    async def wait(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.controller.stop_event.wait(), seconds)

    async def run(self) -> None:
        """Both loops until the stop; one failing ends both, and the controller
        starts the observation again after its backoff."""
        tasks = [
            asyncio.create_task(self.reads()),
            asyncio.create_task(self.watcher.run(self.wait)),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                if (error := task.exception()) is not None:
                    raise error
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task
            await self.reader.close()
            for gate in self.gates.values():
                await gate.close()


async def screened_markets(controller: Controller, now: datetime) -> Mapping[str, str]:
    """For the discovery's fresh slots; nothing unless the observation is activated.
    A fault here never costs the discovery a watch."""
    try:
        terms = await operate.activation(controller.wallet_sessions)
        if operate.day_limit(terms, "observation") <= 0:
            return {}
        return await store.screened(controller.wallet_sessions, now)
    except Exception:  # noqa: BLE001 - the order falls back to the newest launches
        return {}


async def run_observation(controller: Controller, *, key_file: Path) -> None:
    """The live observation. While both switches are off it only looks, once a
    minute, whether that changed: no network module, no key, no approval."""
    while not controller.stop_event.is_set():
        terms = await operate.activation(controller.wallet_sessions)
        if any(operate.day_limit(terms, part) for part in operate.PARTS):
            break
        controller.observe_status = {"state": "DISABLED", "policy": policy.POLICY}
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(controller.stop_event.wait(), ACTIVATION_SECONDS)
    if controller.stop_event.is_set():
        return
    from src.solana.wallets.helius import load_key

    endpoint = load_key(key_file)
    from src.solana.live import net

    await Observer(
        controller,
        helius_reader(controller, key_file),
        ws=net.WebsocketsPort(),
        url=lambda: endpoint.ws_url,
    ).run()
