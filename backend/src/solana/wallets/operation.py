"""The continuous wallet operation's discovery side inside the controller
(RH-CONTINUOUS-WALLET-DISCOVERY-01).

`DiscoveryLedger` is the discovery's only way to the provider budget: one
approval per UTC day (`<series>_D<YYYYMMDD>`, scope `WALLET_DISCOVERY_DAY`,
method `websocket`, consumer DISCOVERY, at most the series' discovery day cap,
ending with its day), one reservation per connection. Before each reservation
it checks the series record again (revoked or expired: nothing more), and the
smallest of: the paced day allowance, the series' discovery total, the
ledger's DISCOVERY share, day, month and billing remainders. A refusal is a
pause, never a fault. `run_discovery` wires the real sockets: the free
PumpPortal feed and the Helius log stream, each failing alone.
"""

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from src.solana.providerbudget import sql as ledger_sql
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)
from src.solana.wallets import discovery as dc
from src.solana.wallets.dayplan import Pacing, allowance, next_release, step_of
from src.solana.wallets.research.history import utc

if TYPE_CHECKING:
    from src.solana.wallets.enrichseries import Controller

OPERATOR: Final = "wallet-enrichment"


def day_approval_id(series_id: str, now: datetime) -> str:
    return f"{series_id}_D{now:%Y%m%d}"


MAX_DAY_APPROVALS: Final = 48  # continuations of one day: a crash loop ends here


def continued_id(day_id: str, number: int) -> str:
    return day_id if number == 1 else f"{day_id}R{number}"


def number_of(day_id: str, approval_id: str) -> int:
    """1 for the day's first approval, 2.. for its continuations."""
    rest = approval_id.removeprefix(day_id)
    return int(rest[1:]) if rest else 1


def next_midnight(now: datetime) -> datetime:
    tomorrow = now.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=UTC)


def discovery_caps(
    status: Mapping[str, Any],
    terms: Mapping[str, Any],
    *,
    approval_used: int,
    series_used: int,
    now: datetime,
    paced: int | None = None,
) -> dict[str, int]:
    """What the discovery may still reserve now, by cap (the smallest binds). `paced`:
    the release of another plan; every other cap stands beside it."""
    plan = status["plan"]
    day, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    used = {(str(c["kind"]), str(c["key"])): int(c["reserved_used"]) for c in status["counters"]}
    running = [p for p in status["billing_periods"] if p.get("running")]
    share = plan["consumer_day_limits"].get(Consumer.DISCOVERY.value)
    day_cap = int(terms["day_credit_limit"])
    # The operation: a calendar month (`series_used` = this month's days); a
    # series: its whole run.
    total = (
        {"DISCOVERY_MONTH": int(terms["month_credit_limit"]) - series_used}
        if "month_credit_limit" in terms
        else {"SERIES_DISCOVERY_TOTAL": int(terms["total_credit_limit"]) - series_used}
    )
    caps = {
        "PACED": (dc.paced_allowance(day_cap, now) if paced is None else min(paced, day_cap))
        - approval_used,
        "SERIES_DISCOVERY_DAY": day_cap - approval_used,
        **total,
        "CONSUMER_DAY": (0 if share is None else int(share))
        - used.get(("CONSUMER_DAY", f"{day}:{Consumer.DISCOVERY.value}"), 0),
        "LEDGER_DAY": int(plan["day_reserved_limit"]) - used.get(("DAY", day), 0),
        "MONTH": int(plan["month_reserved_limit"]) - used.get(("MONTH", month), 0),
        "BILLING": (
            int(running[0]["reserved_limit"])
            - used.get(("BILLING", str(running[0]["period_id"])), 0)
            if len(running) == 1
            else 0
        ),
    }
    return {key: max(0, value) for key, value in caps.items()}


class DiscoveryLedger:
    """The discovery's reservations under the controller's series."""

    def __init__(
        self, controller: "Controller", pacing: Pacing | None = None,
        *, smallest: int = dc.SESSION_RESERVED,
    ) -> None:  # fmt: skip
        self.controller = controller
        # The smallest reservation this gate is asked for. The day counts its requests, too:
        # with extensions of a few credits it needs more of them for the same credits. The
        # running operation asks for whole connections only; less is another permission.
        self.smallest = max(1, min(smallest, dc.SESSION_RESERVED))
        # None in the running operation: the hourly shares of `paced_allowance`.
        self.pacing = pacing
        self.wanted: frozenset[str] = frozenset()  # what the next connection would serve
        self._last_start: datetime | None = None
        self._last_extension: datetime | None = None
        self._step: tuple[datetime, int] | None = None  # and what was reserved as it began
        self.last_refusal: str | None = None
        self.binding: str | None = None
        self._opened_at: dict[str, datetime] = {}
        # The discovery terms as last read from the checked record itself (not
        # from the controller's first round: the discovery may start first).
        self.terms: dict[str, Any] = {}

    def _terms(self) -> dict[str, Any]:
        return dict(self.terms or self.controller.terms.get("discovery") or {})

    async def _day(self, budget: SharedBudget, now: datetime) -> list[tuple[int, dict[str, Any]]]:
        """The day's approvals in order: the first and its continuations."""
        from src.solana.wallets.enrichseries import DISCOVERY_DAY_PATTERN

        day_id = day_approval_id(self.controller.series_id, now)
        return sorted(
            (
                (number_of(day_id, str(row["approval_id"])), dict(row))
                for row in await budget.approvals_with_prefix(day_id)
                if DISCOVERY_DAY_PATTERN.fullmatch(str(row["approval_id"]))
            ),
            key=lambda item: item[0],
        )

    async def _approval(
        self, budget: SharedBudget, now: datetime, day_used: int, day_asked: int
    ) -> str | None:
        """Today's open approval. A stop consumes it (`close_day`); the next
        start the same day continues with a new one over what is left of the
        day's limits, so a restart neither ends the day nor adds to it: not to its
        credits, and not to its requests (`day_asked` of them were made). A
        revoked approval is an operator's decision and is not continued."""
        from src.solana.wallets.enrichseries import DISCOVERY_SCOPE, ORDER

        day_id = day_approval_id(self.controller.series_id, now)
        existing = await self._day(budget, now)
        number, info = existing[-1] if existing else (1, None)
        if any(row["state"] == ApprovalState.REVOKED for _, row in existing):
            return None
        if info is not None and info["state"] == ApprovalState.CONSUMED:
            number, info = number + 1, None
            if number > MAX_DAY_APPROVALS:
                return None
        approval_id = continued_id(day_id, number)
        terms = self._terms()
        limit = int(terms["day_credit_limit"])
        left, requests = limit - day_used, limit // self.smallest + 1 - day_asked
        if info is None:
            if left <= 0 or requests <= 0:
                return None
            ends = next_midnight(now)
            await budget.issue(
                ApprovalSpec(
                    approval_id=approval_id,
                    scope=DISCOVERY_SCOPE,
                    provider=HELIUS_FREE,
                    methods=(dc.WS_METHOD,),
                    max_duration_seconds=max(1, int((ends - now).total_seconds())),
                    wallet_limit=0,
                    request_limit=requests,
                    credit_limit=left,
                    starts_at=now,
                    ends_at=ends,
                    issued_by=OPERATOR,
                    provenance={
                        "series": self.controller.series_id,
                        "day": now.date().isoformat(),
                        "order": ORDER,
                        "rules": dc.RULES,
                    },
                )
            )
            info = await budget.approval(approval_id)
        if info is None:
            return None
        if info["state"] == ApprovalState.ISSUED:
            await budget.activate(approval_id, actor=OPERATOR)
        elif info["state"] != ApprovalState.ACTIVE:
            return None
        return approval_id

    async def _recall(
        self, budget: SharedBudget, days: Sequence[str], used: int, now: datetime
    ) -> None:
        """What an earlier ledger reserved in this step and when it last did: a restart
        begins no step and lets no connection wait less."""
        if self.pacing is None or self._step is not None:
            return
        rv, step = ledger_sql.reservations.c, step_of(self.pacing, now)
        async with budget.sessions() as session:
            rows = (
                await session.execute(
                    select(rv.created_at, rv.reserved)
                    .where(rv.approval_id.in_(days))
                    .order_by(rv.created_at)
                )
            ).all()
        made = [(utc(row.created_at), int(row.reserved)) for row in rows]
        self._step = step, max(0, used - sum(r for at, r in made if at >= step))
        if made and self._last_start is None:  # which of them began a connection is not told
            self._last_start = made[-1][0]

    def _released(
        self, used: int, credits: int, now: datetime, after: datetime | None
    ) -> int | None:
        if self.pacing is None:
            return None
        limit = int(self._terms()["day_credit_limit"])
        step = step_of(self.pacing, now)
        if self._step is None or self._step[0] != step:  # nothing is reserved unasked
            self._step = step, used
        return allowance(
            self.pacing, limit, now, used=used, cost=credits, last_start=after,
            wanted=self.wanted, before=self._step[1],
        )  # fmt: skip

    @property
    def recheck_seconds(self) -> float | None:
        """How long a refused gate waits; None: the discovery's own interval."""
        if self.pacing is None:
            return None
        now = self.controller.clock()
        return max(1.0, (next_release(self.pacing, now) - now).total_seconds())

    async def reserve_session(self, credits: int) -> Any | None:
        return await self._reserve(credits)

    async def _reserve(self, credits: int, *, extends: bool = False) -> Any | None:
        from src.solana.wallets.enrichseries import (
            DISCOVERY_DAY_PATTERN,
            SeriesRefused,
            approval_record,
            check_series,
        )

        controller = self.controller
        budget = controller.budget_factory()
        now = controller.clock()
        try:
            series = check_series(
                await approval_record(budget, controller.series_id),
                code_sha=controller.code_sha,
                now=now,
            )
        except SeriesRefused as refused:
            self.last_refusal = refused.code
            return None
        self.terms = dict(dict(series.get("provenance") or {}).get("discovery") or {})
        if not self.terms or int(self.terms.get("day_credit_limit") or 0) <= 0:
            self.last_refusal = "DISCOVERY_NOT_GRANTED"
            return None
        monthly = "month_credit_limit" in self.terms
        try:
            status = await budget.status()
            prefix = f"{controller.series_id}_D" + (f"{now:%Y%m}" if monthly else "")
            days = [
                row
                for row in await budget.approvals_with_prefix(prefix)
                if DISCOVERY_DAY_PATTERN.fullmatch(str(row["approval_id"]))
            ]
            used = {
                (str(c["kind"]), str(c["key"])): int(c["reserved_used"]) for c in status["counters"]
            }
            day_id = day_approval_id(controller.series_id, now)
            day_used = sum(
                used.get(("APPROVAL", str(r["approval_id"])), 0)
                for r in days
                if str(r["approval_id"]).startswith(day_id)
            )
            today = [
                str(r["approval_id"]) for r in days if str(r["approval_id"]).startswith(day_id)
            ]
            await self._recall(budget, today, day_used, now)
            after = self._last_start
            if extends and self._last_extension is not None:  # each waits from the one before
                after = max(after or self._last_extension, self._last_extension)
            caps = discovery_caps(
                status,
                self._terms(),
                approval_used=day_used,
                series_used=sum(used.get(("APPROVAL", str(r["approval_id"])), 0) for r in days),
                now=now,
                paced=self._released(day_used, credits, now, after),
            )
            self.binding = min(caps, key=lambda key: caps[key])
            if caps[self.binding] < credits:
                self.last_refusal = f"CAP:{self.binding}"
                return None
            asked = sum(
                int(c["requests"]) for c in status["counters"]
                if c["kind"] == "APPROVAL" and str(c["key"]) in today
            )  # fmt: skip
            opened = await self._approval(budget, now, day_used, asked)
            if opened is None:
                self.last_refusal = "DAY_APPROVAL_NOT_ACTIVE"
                return None
            reservation = await budget.reserve(
                consumer=Consumer.DISCOVERY,
                approval_id=opened,
                method=dc.WS_METHOD,
                reserved=credits,
                expected=credits,
            )
        except BudgetRefused as refused:
            self.last_refusal = refused.code
            return None
        self.last_refusal = None
        if extends:
            self._last_extension = now
        else:
            self._last_start, self._opened_at[str(reservation.id)] = now, now
        # Counted when reserved, not when the connection ends: the day's
        # reserved credits on the dashboard include the running session.
        with contextlib.suppress(Exception):
            async with self.controller.wallet_sessions.begin() as session:
                await dc.bump_day(
                    session,
                    now.date(),
                    dc.HELIUS_SOURCE,
                    now,
                    credits_reserved=int(reservation.reserved),
                    fixture=self.controller.is_fixture,
                )
        return (budget, reservation)

    async def extend_session(self, credits: int) -> Any | None:
        """More credits for the connection that is open, under every cap of a new one. Its
        seconds are counted with the first reservation, not again with this one."""
        # No connection begins: the next one waits from the last that did.
        return await self._reserve(credits, extends=True)

    async def settle_session(
        self, handle: Any, *, received_bytes: int, outcome: str, messages: int = 0
    ) -> None:
        budget, reservation = handle
        now = self.controller.clock()
        opened = self._opened_at.pop(str(reservation.id), now)
        with contextlib.suppress(BudgetRefused, ValueError):
            await budget.settle(reservation.id, sent=True, outcome=outcome[:60])
        async with self.controller.wallet_sessions.begin() as session:
            await dc.bump_day(
                session,
                opened.date(),
                dc.HELIUS_SOURCE,
                now,
                messages=messages,
                # An extension is no connection of its own: its bytes are in the first one.
                estimated=Decimal(
                    0 if outcome == "EXTENDED" else dc.estimated_credits(received_bytes)
                ),
                connected_seconds=int((now - opened).total_seconds()),
                fixture=self.controller.is_fixture,
            )

    async def close_day(self) -> None:
        """At the controller's end: today's discovery approval is consumed (no
        approval of a stopped series stays open)."""
        budget = self.controller.budget_factory()
        with contextlib.suppress(BudgetRefused, ValueError):
            for _, info in await self._day(budget, self.controller.clock()):
                if info["state"] == ApprovalState.ACTIVE:
                    await budget.finish(str(info["approval_id"]), actor=OPERATOR)


async def run_discovery(controller: "Controller", *, key_file: Path) -> None:
    """The real discovery until the controller stops (the controller restarts
    it after a fault; `DiscoveryFatal` ends the controller)."""
    from src.solana.wallets.helius import load_key

    status = controller.discovery_status or dc.DiscoveryStatus()
    controller.discovery_status = status
    ledger = DiscoveryLedger(controller)
    endpoint = load_key(key_file)
    # The network module only past the key file, inside the running series'
    # controller (it checked its approval before starting this task).
    from src.solana.live import net
    from src.solana.wallets.observe.service import screened_markets

    stop = controller.stop_event
    now = controller.clock()
    await dc.seed_known_markets(controller.wallet_sessions, now, fixture=controller.is_fixture)
    watcher = dc.TradeWatcher(
        controller.wallet_sessions,
        port=net.WebsocketsPort(),
        url=lambda: endpoint.ws_url,
        ledger=ledger,
        source=dc.live_source(controller.series_id, fixture=controller.is_fixture),
        status=status,
        stop=stop,
        fixture=controller.is_fixture,
        clock=controller.clock,
        screened=lambda now: screened_markets(controller, now),
    )
    feed = dc.LaunchFeed(
        controller.wallet_sessions,
        port=net.WebsocketsPort(),
        status=status,
        stop=stop,
        fixture=controller.is_fixture,
        clock=controller.clock,
    )
    tasks = [asyncio.create_task(watcher.run()), asyncio.create_task(feed.run())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            error = task.exception()
            if error is not None:
                raise error
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        await ledger.close_day()


__all__ = [
    "DiscoveryLedger",
    "day_approval_id",
    "discovery_caps",
    "run_discovery",
]
