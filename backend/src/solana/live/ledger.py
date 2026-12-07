"""Provider budgets per day, per month and per approved run: persistent, atomic.

Every spend names its provider and what it costs (credits by the provider's
own cost model, requests, HTTP attempts, WebSocket messages and bytes,
reconnects). It is charged to three ledger rows at once — the provider's
current UTC day, its current UTC calendar month, and the approved run key —
in **one transaction** by conditional updates:

    UPDATE … SET credits_used = credits_used + :c, …
     WHERE <row> AND exhausted IS NULL AND credits_used + :c <= credits_limit …

A spend that would cross any limit changes nothing, marks that row exhausted
(with the quantity that ran out) and raises `BudgetExhausted`. Two observers,
or two tasks of one observer, therefore cannot together spend past a limit,
and a restart continues from the stored counters.

There is no reset. A day or month that ran out stays exhausted; the next day
or month is a new row with the same limits. The run row is keyed by the
approval (e.g. `RH_SOLANA_LIVE_OBSERVATION_02`): once exhausted it stays
exhausted forever, like Stage 02's budget key. Limits are fixed per row: a
plan that differs from a row's stored limits is refused, so a budget cannot be
raised by editing configuration in the middle of a period.

Providers are independent. An exhausted Helius day stops only Helius calls
(enrichment); the free PumpPortal discovery keeps running within its own caps.
Nothing here ever switches provider or buys anything.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.discovery.sql import provider_budgets
from src.solana.live.budget import BudgetExhausted
from src.solana.live.costs import PeriodLimits, Provider, ProviderPlan, credit_report

COUNTERS: Final = ("credits", "requests", "ws_messages", "ws_bytes", "reconnects")
_USED: Final = {
    "credits": "credits_used",
    "requests": "requests",
    "ws_messages": "ws_messages",
    "ws_bytes": "ws_bytes",
    "reconnects": "reconnects",
}


class Period(StrEnum):
    DAY = "DAY"
    MONTH = "MONTH"
    RUN = "RUN"


class LimitsChanged(RuntimeError):
    """A plan whose limits differ from a period's stored ones: refused."""


class _Refused(Exception):
    def __init__(self, period: "Period", start: str, code: str) -> None:
        super().__init__(code)
        self.period, self.start, self.code = period, start, code


@dataclass(frozen=True)
class Spend:
    credits: int = 0
    requests: int = 0
    http_attempts: int = 0
    ws_messages: int = 0
    ws_bytes: int = 0
    reconnects: int = 0
    method: str | None = None

    def __post_init__(self) -> None:
        for name in ("credits", "requests", "http_attempts", "ws_messages", "ws_bytes"):
            if getattr(self, name) < 0:
                raise ValueError(f"A spend cannot be negative ({name})")
        if self.reconnects < 0:
            raise ValueError("A spend cannot be negative (reconnects)")


def period_start(period: Period, now: datetime, run_key: str) -> str:
    now = now.astimezone(UTC)
    if period == Period.DAY:
        return now.date().isoformat()
    if period == Period.MONTH:
        return f"{now.year:04d}-{now.month:02d}"
    return run_key


def _limit_values(limits: PeriodLimits) -> dict[str, int | None]:
    return {f"{name}_limit": getattr(limits, name) for name in COUNTERS}


class ProviderLedger:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        plans: Mapping[Provider, ProviderPlan],
        *,
        run_key: str,
        run_limits: Mapping[Provider, PeriodLimits],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not run_key or len(run_key) > 60:
            raise ValueError("A run key names the approval, 1..60 characters")
        self.sessions, self.plans, self.run_key = sessions, dict(plans), run_key
        self.run_limits, self._clock = dict(run_limits), clock

    def _limits(self, provider: Provider, period: Period) -> PeriodLimits:
        if period == Period.RUN:
            return self.run_limits.get(provider, PeriodLimits())
        plan = self.plans[provider]
        return plan.day if period == Period.DAY else plan.month

    async def _ensure(
        self, session: AsyncSession, provider: Provider, period: Period, start: str, now: datetime
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        limits = _limit_values(self._limits(provider, period))
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await session.execute(
            insert(provider_budgets)
            .values(
                provider=provider.value,
                period=period.value,
                period_start=start,
                credits_used=0,
                requests=0,
                http_attempts=0,
                ws_messages=0,
                ws_bytes=0,
                reconnects=0,
                by_method={},
                exhausted=None,
                updated_at=now,
                **limits,
            )
            .on_conflict_do_nothing()
        )
        row = (
            await session.execute(
                select(provider_budgets).where(
                    provider_budgets.c.provider == provider.value,
                    provider_budgets.c.period == period.value,
                    provider_budgets.c.period_start == start,
                )
            )
        ).one()
        stored = {name: getattr(row, name) for name in limits}
        if stored != limits:
            raise LimitsChanged(
                f"{provider.value} {period.value} {start} was opened with other limits"
            )

    async def spend(self, provider: Provider, spend: Spend) -> None:
        """Charge `spend` to the provider's day, month and run rows, or raise."""
        now = self._clock()
        periods = [(period, period_start(period, now, self.run_key)) for period in Period]
        try:
            async with self.sessions.begin() as session:
                for period, start in periods:
                    await self._ensure(session, provider, period, start, now)
                for period, start in periods:
                    await self._charge(session, provider, period, start, spend, now)
        except _Refused as refused:  # the transaction rolled back: nothing was spent
            await self._mark(provider, refused.period, refused.start, refused.code, now)
            raise BudgetExhausted(refused.code) from None

    async def _charge(
        self,
        session: AsyncSession,
        provider: Provider,
        period: Period,
        start: str,
        spend: Spend,
        now: datetime,
    ) -> None:
        where = and_(
            provider_budgets.c.provider == provider.value,
            provider_budgets.c.period == period.value,
            provider_budgets.c.period_start == start,
            provider_budgets.c.exhausted.is_(None),
            *(
                or_(
                    provider_budgets.c[f"{name}_limit"].is_(None),
                    provider_budgets.c[_USED[name]] + getattr(spend, name)
                    <= provider_budgets.c[f"{name}_limit"],
                )
                for name in COUNTERS
            ),
        )
        values: dict[str, Any] = {
            _USED[name]: provider_budgets.c[_USED[name]] + getattr(spend, name) for name in COUNTERS
        }
        values["http_attempts"] = provider_budgets.c.http_attempts + spend.http_attempts
        values["updated_at"] = now
        done = await session.execute(update(provider_budgets).where(where).values(values))
        if done.rowcount != 1:  # type: ignore[attr-defined]
            raise _Refused(period, start, await self._why(session, provider, period, start, spend))
        if spend.method is not None:
            await self._count_method(session, provider, period, start, spend.method)

    async def _why(
        self, session: AsyncSession, provider: Provider, period: Period, start: str, spend: Spend
    ) -> str:
        row = (
            await session.execute(
                select(provider_budgets).where(
                    provider_budgets.c.provider == provider.value,
                    provider_budgets.c.period == period.value,
                    provider_budgets.c.period_start == start,
                )
            )
        ).one()
        if row.exhausted is not None:
            return str(row.exhausted)
        for name in COUNTERS:
            limit = getattr(row, f"{name}_limit")
            if limit is not None and getattr(row, _USED[name]) + getattr(spend, name) > limit:
                return f"{provider.value}_{period.value}_{name.upper()}_EXHAUSTED"
        return f"{provider.value}_{period.value}_REFUSED"  # pragma: no cover - defensive

    async def _count_method(
        self, session: AsyncSession, provider: Provider, period: Period, start: str, method: str
    ) -> None:
        where = and_(
            provider_budgets.c.provider == provider.value,
            provider_budgets.c.period == period.value,
            provider_budgets.c.period_start == start,
        )
        row = (await session.execute(select(provider_budgets.c.by_method).where(where))).one()
        counts = dict(row.by_method or {})
        counts[method] = int(counts.get(method, 0)) + 1
        await session.execute(update(provider_budgets).where(where).values(by_method=counts))

    async def _mark(
        self, provider: Provider, period: Period, start: str, code: str, now: datetime
    ) -> None:
        async with self.sessions.begin() as session:
            await session.execute(
                update(provider_budgets)
                .where(
                    provider_budgets.c.provider == provider.value,
                    provider_budgets.c.period == period.value,
                    provider_budgets.c.period_start == start,
                    provider_budgets.c.exhausted.is_(None),
                )
                .values(exhausted=code, updated_at=now)
            )

    async def exhausted(self, provider: Provider) -> str | None:
        """Why the provider cannot spend now (its day, month or run ran out), if so."""
        now = self._clock()
        async with self.sessions() as session:
            for period in Period:
                row = (
                    await session.execute(
                        select(provider_budgets.c.exhausted).where(
                            provider_budgets.c.provider == provider.value,
                            provider_budgets.c.period == period.value,
                            provider_budgets.c.period_start
                            == period_start(period, now, self.run_key),
                        )
                    )
                ).first()
                if row is not None and row.exhausted is not None:
                    return str(row.exhausted)
        return None


async def ledger_rows(sessions: async_sessionmaker[AsyncSession]) -> list[dict[str, Any]]:
    """Every stored period row, newest first (for the cockpit and the CLI)."""
    async with sessions() as session:
        rows = await session.execute(
            select(provider_budgets).order_by(
                provider_budgets.c.updated_at.desc(), provider_budgets.c.provider
            )
        )
        return [
            {
                "provider": row.provider,
                "period": row.period,
                "period_start": row.period_start,
                "credits_used": row.credits_used,
                "credits_limit": row.credits_limit,
                "requests": row.requests,
                "requests_limit": row.requests_limit,
                "http_attempts": row.http_attempts,
                "ws_messages": row.ws_messages,
                "ws_messages_limit": row.ws_messages_limit,
                "ws_bytes": row.ws_bytes,
                "ws_bytes_limit": row.ws_bytes_limit,
                "reconnects": row.reconnects,
                "reconnects_limit": row.reconnects_limit,
                "by_method": dict(sorted((row.by_method or {}).items())),
                "exhausted": row.exhausted,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
                "credits": credit_report(
                    row.provider,
                    row.period,
                    row.period_start,
                    int(row.credits_used),
                    {str(k): int(v) for k, v in (row.by_method or {}).items()},
                ),
            }
            for row in rows
        ]


__all__ = [
    "LimitsChanged",
    "Period",
    "ProviderLedger",
    "Spend",
    "ledger_rows",
    "period_start",
]
