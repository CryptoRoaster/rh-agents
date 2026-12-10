"""The shared provider budget: one persistent ledger for every consumer, fail closed.

Every provider call is **reserved before it is sent** — atomically, in one
transaction — against all of these at once:

- the provider's UTC day and UTC month (the binding 20,000 / 600,000 reserved
  credits),
- the provider's *registered* billing period (registered explicitly, never
  derived from the clock),
- the consumer's share of the day (discovery, wallet intelligence, ATLAS,
  monitoring: they share the day and month, each within its share),
- the one-time approval it runs under (credit, request and wallet caps, start,
  end, maximum duration, allowed methods).

A reservation that would cross any cap changes nothing, marks that row
exhausted and is refused (`BudgetRefused`); an exhausted row stays exhausted.
Concurrent reservations cannot together pass a cap: each counter changes only
by a conditional `UPDATE … WHERE used + :n <= limit`, and the clock row is
locked for the transaction. A settled reservation keeps its credits counted;
only a request proven **not sent** is released. A crash between reserve and
settle leaves the reservation RESERVED — still counted.

Plan: the limits are written into the ledger identity at `init_ledger` and
read from there; editing code or configuration does not raise them.

Time: the ledger keeps a persistent watermark (the latest time it accepted).
A clock earlier than the watermark (beyond a small tolerance) is refused
(`CLOCK_REGRESSION`) until real time passes the watermark again. A clock far
ahead of the watermark is accepted but recorded (`CLOCK_FORWARD_JUMP`): moving
the clock forward spends *future* days' rows — it cannot create budget,
because each day row exists once and the registered billing period caps the
total. No billing period is ever opened from the clock: past the registered
period's end every reservation is refused (`BILLING_PERIOD_UNREGISTERED`).

Approvals: issued once, activated once (its effective end is then fixed at
`min(ends_at, activation + max_duration)`), consumed once. A consumed,
expired or revoked approval is never usable again, and the approvals LIVE01
and LIVE02 used are refused by code whatever any database says.

Limits of this protection (stated, not hidden): it guards against bugs,
crashes, concurrency, restarts, database switches and accidental clock
changes. A privileged local operator who can write the ledger database, pin
another ledger id or change the code can bypass it; the ledger does not claim
to be tamper-proof against its own operator.
"""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.live.costs import HELIUS_DAILY_CREDITS, HELIUS_MONTHLY_CREDITS
from src.solana.providerbudget.persistence import LedgerUnavailable
from src.solana.providerbudget.sql import (
    approval_events,
    approval_wallets,
    approvals,
    billing_periods,
    billing_records,
    clock,
    clock_events,
    counters,
    identity,
    reservations,
)

# The approvals LIVE01 and LIVE02 ran under: consumed for good, refused by code.
CONSUMED_APPROVALS: Final = frozenset(
    {"RH_SOLANA_LIVE_OBSERVATION_01", "RH_SOLANA_LIVE_OBSERVATION_02"}
)
HELIUS_FREE: Final = "HELIUS_FREE"
HELIUS_FREE_PLAN_CREDITS: Final = 1_000_000


class Consumer(StrEnum):
    DISCOVERY = "DISCOVERY"
    WALLET_INTEL = "WALLET_INTEL"
    ATLAS = "ATLAS"
    MONITORING = "MONITORING"


class ApprovalState(StrEnum):
    ISSUED = "ISSUED"
    ACTIVE = "ACTIVE"
    CONSUMED = "CONSUMED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class BudgetRefused(RuntimeError):
    """The reservation would cross a cap, or its preconditions fail: nothing sent."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LedgerPlan:
    """Fixed at init and stored in the ledger identity; never read from config later."""

    provider: str = HELIUS_FREE
    day_reserved_limit: int = HELIUS_DAILY_CREDITS
    month_reserved_limit: int = HELIUS_MONTHLY_CREDITS
    consumer_day_limits: Mapping[str, int] = field(
        default_factory=lambda: {
            Consumer.DISCOVERY.value: 13_000,
            Consumer.WALLET_INTEL.value: 5_000,
            Consumer.ATLAS.value: 1_000,
            Consumer.MONITORING.value: 1_000,
        }
    )
    clock_tolerance_seconds: int = 5
    forward_jump_audit_seconds: int = 6 * 3600

    def __post_init__(self) -> None:
        limits = dict(self.consumer_day_limits)
        if self.day_reserved_limit <= 0 or self.month_reserved_limit < self.day_reserved_limit:
            raise ValueError("A day cap must be positive and not above the month cap")
        if any(value < 0 for value in limits.values()):
            raise ValueError("A consumer share cannot be negative")
        if sum(limits.values()) > self.day_reserved_limit:
            raise ValueError("The consumers' shares exceed the day cap")
        if not set(limits) <= {item.value for item in Consumer}:
            raise ValueError("Unknown consumer in the plan")

    def document(self) -> dict[str, Any]:
        value = asdict(self)
        value["consumer_day_limits"] = dict(sorted(self.consumer_day_limits.items()))
        return value


def _sha(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("A ledger time needs a time zone")
    return value.astimezone(UTC)


def _stored(value: datetime) -> datetime:
    """SQLite gives naive UTC back; PostgreSQL gives aware values."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class BillingPeriodSpec:
    provider: str
    period_id: str
    starts_at: datetime
    ends_at: datetime
    provider_plan_credits: int
    reserved_limit: int
    provenance: Mapping[str, Any]


@dataclass(frozen=True)
class BillingStatement:
    """A provider usage figure as someone stated it — with its provenance."""

    provider: str
    period_id: str
    credits_used: int
    basis: str  # OPERATOR_STATEMENT, PROVIDER_DASHBOARD
    provenance: Mapping[str, Any]
    as_of: datetime | None = None


# The billing period LIVE02's plan named, and the operator's confirmed usage:
# a historical statement with provenance, not a live dashboard value.
HELIUS_PERIOD_2026_12: Final = BillingPeriodSpec(
    provider=HELIUS_FREE,
    period_id="2026-12-06/2027-01-06",
    starts_at=datetime(2026, 12, 6, tzinfo=UTC),
    ends_at=datetime(2027, 1, 6, tzinfo=UTC),
    provider_plan_credits=HELIUS_FREE_PLAN_CREDITS,
    reserved_limit=HELIUS_MONTHLY_CREDITS,
    provenance={
        "source": "operator (RH_SOLANA_WALLET_GRAPH_01): billing period 06.12.2026-06.01.2027",
        "time_of_day": "not stated; UTC midnight assumed",
    },
)
OPERATOR_STATEMENT_2026_12: Final = BillingStatement(
    provider=HELIUS_FREE,
    period_id=HELIUS_PERIOD_2026_12.period_id,
    credits_used=1_026,
    basis="OPERATOR_STATEMENT",
    provenance={
        "statement": "1026 credits used (operator confirmation after LIVE02, 'genau 1.026')",
        "order": "RH_SOLANA_WALLET_GRAPH_01",
        "note": "historical operator statement, not a current dashboard reading",
    },
)


@dataclass(frozen=True)
class ApprovalSpec:
    approval_id: str
    scope: str
    provider: str
    methods: Sequence[str]
    max_duration_seconds: int
    wallet_limit: int
    request_limit: int
    credit_limit: int
    starts_at: datetime
    ends_at: datetime
    issued_by: str
    provenance: Mapping[str, Any]


@dataclass(frozen=True)
class Reservation:
    id: UUID
    provider: str
    consumer: str
    approval_id: str
    method: str
    reserved: int
    expected: int
    created_at: datetime


class _Refused(Exception):
    def __init__(self, code: str, row: tuple[str, str, str] | None = None) -> None:
        super().__init__(code)
        self.code, self.row = code, row


# The approvals LIVE01 and LIVE02 consumed, recorded as such in every new ledger.
_HISTORICAL: Final = (
    ("RH_SOLANA_LIVE_OBSERVATION_01", "LIVE_OBSERVATION", 0, 0),
    ("RH_SOLANA_LIVE_OBSERVATION_02", "DISCOVERY_LIVE_OBSERVATION", 4_000, 5_000),
)


async def init_ledger(
    sessions: async_sessionmaker[AsyncSession],
    *,
    label: str,
    now: datetime,
    plan: LedgerPlan | None = None,
    periods: Sequence[BillingPeriodSpec] = (HELIUS_PERIOD_2026_12,),
    statements: Sequence[BillingStatement] = (OPERATOR_STATEMENT_2026_12,),
) -> UUID:
    """Create the ledger identity once. Refused if one exists: never re-created."""
    now = aware(now)
    plan = plan or LedgerPlan()
    if not label or len(label) > 80:
        raise ValueError("A ledger label is 1..80 characters")
    ledger_id = uuid4()
    async with sessions.begin() as session:
        if (await session.execute(select(func.count()).select_from(identity))).scalar_one():
            raise LedgerUnavailable("This database already holds a ledger; it is never re-created")
        document = plan.document()
        await session.execute(
            identity.insert().values(
                singleton=1,
                ledger_id=ledger_id,
                label=label,
                created_at=now,
                plan=document,
                plan_sha256=_sha(document),
            )
        )
        await session.execute(clock.insert().values(singleton=1, watermark=now, updated_at=now))
        for approval_id, scope, requests, credits in _HISTORICAL:
            await session.execute(
                approvals.insert().values(
                    approval_id=approval_id,
                    scope=scope,
                    provider=HELIUS_FREE,
                    methods=[],
                    max_duration_seconds=1,
                    wallet_limit=0,
                    request_limit=requests,
                    credit_limit=credits,
                    starts_at=now,
                    ends_at=now,
                    state=ApprovalState.CONSUMED,
                    issued_at=now,
                    finished_at=now,
                    issued_by="ledger-init",
                    provenance={"note": "consumed by its run before this ledger existed"},
                )
            )
    for spec in periods:
        await register_billing_period(sessions, spec, now=now)
    for statement in statements:
        await record_billing_statement(sessions, statement, now=now)
    return ledger_id


async def register_billing_period(
    sessions: async_sessionmaker[AsyncSession], spec: BillingPeriodSpec, *, now: datetime
) -> None:
    start, end = aware(spec.starts_at), aware(spec.ends_at)
    if end <= start or end - start > timedelta(days=31, hours=1):
        raise ValueError("A billing period is a positive span of at most 31 days")
    if spec.reserved_limit <= 0 or spec.reserved_limit > spec.provider_plan_credits:
        raise ValueError("A period's reserved cap is positive and within the provider plan")
    async with sessions.begin() as session:
        overlap = (
            await session.execute(
                select(func.count())
                .select_from(billing_periods)
                .where(
                    billing_periods.c.provider == spec.provider,
                    billing_periods.c.starts_at < end,
                    billing_periods.c.ends_at > start,
                )
            )
        ).scalar_one()
        if overlap:
            raise ValueError("Billing periods of one provider never overlap")
        await session.execute(
            billing_periods.insert().values(
                provider=spec.provider,
                period_id=spec.period_id,
                starts_at=start,
                ends_at=end,
                provider_plan_credits=spec.provider_plan_credits,
                reserved_limit=spec.reserved_limit,
                registered_at=aware(now),
                provenance=dict(spec.provenance),
            )
        )


async def record_billing_statement(
    sessions: async_sessionmaker[AsyncSession], statement: BillingStatement, *, now: datetime
) -> None:
    if statement.credits_used < 0:
        raise ValueError("Credits used cannot be negative")
    async with sessions.begin() as session:
        await session.execute(
            billing_records.insert().values(
                id=uuid4(),
                provider=statement.provider,
                period_id=statement.period_id,
                credits_used=statement.credits_used,
                as_of=None if statement.as_of is None else aware(statement.as_of),
                recorded_at=aware(now),
                basis=statement.basis,
                provenance=dict(statement.provenance),
            )
        )


def _day(now: datetime) -> str:
    return now.strftime("%Y-%m-%d")


def _month(now: datetime) -> str:
    return now.strftime("%Y-%m")


class SharedBudget:
    """The ledger as one process sees it: pinned to one ledger id, with a clock."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        ledger_id: UUID,
        clock_source: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.sessions, self.ledger_id, self._clock = sessions, ledger_id, clock_source

    def _now(self) -> datetime:
        return aware(self._clock())

    async def _plan(self, session: AsyncSession) -> LedgerPlan:
        try:
            rows = (await session.execute(select(identity))).all()
        except DBAPIError as error:
            raise LedgerUnavailable("The budget ledger is not migrated or not reachable") from error
        if len(rows) != 1:
            raise LedgerUnavailable("The budget ledger has no identity; it is never created here")
        row = rows[0]
        if row.ledger_id != self.ledger_id:
            raise LedgerUnavailable(
                f"Ledger {row.ledger_id} is not the pinned ledger {self.ledger_id}"
            )
        if _sha(row.plan) != row.plan_sha256:
            raise LedgerUnavailable("The ledger plan does not match its digest")
        document = dict(row.plan)
        return LedgerPlan(**document)

    async def check(self) -> LedgerPlan:
        async with self.sessions() as session:
            return await self._plan(session)

    # -- reserving -----------------------------------------------------------

    async def reserve(
        self,
        *,
        consumer: Consumer,
        approval_id: str,
        method: str,
        reserved: int,
        expected: int,
        wallet: str | None = None,
    ) -> Reservation:
        if approval_id in CONSUMED_APPROVALS:
            raise BudgetRefused("APPROVAL_CONSUMED")
        if reserved <= 0 or not 0 <= expected <= reserved:
            raise ValueError("A reservation is positive and covers what is expected")
        now = self._now()
        events: list[tuple[str, datetime, str]] = []
        try:
            async with self.sessions.begin() as session:
                plan = await self._plan(session)
                await self._tick(session, plan, now, events)
                approval = await self._approval_in_use(session, plan, approval_id, method, now)
                period = await self._period(session, plan.provider, now)
                day = _day(now)
                share = plan.consumer_day_limits.get(consumer.value)
                if share is None:
                    raise _Refused("CONSUMER_UNKNOWN")
                rows = [
                    ("DAY", day, plan.day_reserved_limit, None),
                    ("MONTH", _month(now), plan.month_reserved_limit, None),
                    ("BILLING", period.period_id, int(period.reserved_limit), None),
                    ("CONSUMER_DAY", f"{day}:{consumer.value}", share, None),
                    ("APPROVAL", approval_id, approval.credit_limit, approval.request_limit),
                ]
                for kind, key, limit, requests in rows:
                    await self._open(session, plan.provider, kind, key, limit, requests, now)
                for kind, key, _, _ in rows:
                    await self._charge(session, plan.provider, kind, key, reserved, expected, now)
                if wallet is not None:
                    await self._wallet(session, approval_id, approval.wallet_limit, wallet, now)
                reservation = Reservation(
                    id=uuid4(),
                    provider=plan.provider,
                    consumer=consumer.value,
                    approval_id=approval_id,
                    method=method,
                    reserved=reserved,
                    expected=expected,
                    created_at=now,
                )
                await session.execute(
                    reservations.insert().values(
                        id=reservation.id,
                        provider=plan.provider,
                        consumer=consumer.value,
                        approval_id=approval_id,
                        method=method,
                        reserved=reserved,
                        expected=expected,
                        state="RESERVED",
                        counter_keys=[[kind, key] for kind, key, _, _ in rows],
                        created_at=now,
                    )
                )
        except _Refused as refused:
            await self._after_refusal(refused, approval_id, now, events)
            raise BudgetRefused(refused.code) from None
        await self._events(events)
        return reservation

    async def _tick(
        self,
        session: AsyncSession,
        plan: LedgerPlan,
        now: datetime,
        events: list[tuple[str, datetime, str]],
    ) -> None:
        row = (
            await session.execute(select(clock).where(clock.c.singleton == 1).with_for_update())
        ).one_or_none()
        if row is None:
            raise _Refused("CLOCK_UNINITIALISED")
        watermark = _stored(row.watermark)
        if now < watermark - timedelta(seconds=plan.clock_tolerance_seconds):
            events.append(("CLOCK_REGRESSION", watermark, "refused: before the watermark"))
            raise _Refused("CLOCK_REGRESSION")
        if now > watermark + timedelta(seconds=plan.forward_jump_audit_seconds):
            events.append(("CLOCK_FORWARD_JUMP", watermark, "accepted and recorded"))
        if now > watermark:
            await session.execute(
                update(clock).where(clock.c.singleton == 1).values(watermark=now, updated_at=now)
            )

    async def _approval_in_use(
        self, session: AsyncSession, plan: LedgerPlan, approval_id: str, method: str, now: datetime
    ) -> Any:
        row = (
            await session.execute(
                select(approvals).where(approvals.c.approval_id == approval_id).with_for_update()
            )
        ).one_or_none()
        if row is None:
            raise _Refused("APPROVAL_UNKNOWN")
        if row.state != ApprovalState.ACTIVE:
            raise _Refused(f"APPROVAL_{row.state}")
        if row.provider != plan.provider:
            raise _Refused("APPROVAL_PROVIDER_MISMATCH")
        if method not in (row.methods or []):
            raise _Refused("APPROVAL_METHOD_NOT_ALLOWED")
        if now < _stored(row.starts_at):
            raise _Refused("APPROVAL_NOT_STARTED")
        if row.effective_end is None or now >= _stored(row.effective_end):
            raise _Refused("APPROVAL_EXPIRED")
        return row

    async def _period(self, session: AsyncSession, provider: str, now: datetime) -> Any:
        row = (
            await session.execute(
                select(billing_periods).where(
                    billing_periods.c.provider == provider,
                    billing_periods.c.starts_at <= now,
                    billing_periods.c.ends_at > now,
                )
            )
        ).one_or_none()
        if row is None:
            raise _Refused("BILLING_PERIOD_UNREGISTERED")
        return row

    async def _open(
        self,
        session: AsyncSession,
        provider: str,
        kind: str,
        key: str,
        limit: int | None,
        requests: int | None,
        now: datetime,
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await session.execute(
            insert(counters)
            .values(
                provider=provider,
                kind=kind,
                key=key,
                reserved_limit=limit,
                request_limit=requests,
                reserved_used=0,
                expected_used=0,
                requests=0,
                released=0,
                exhausted=None,
                opened_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing()
        )
        row = (
            await session.execute(
                select(counters.c.reserved_limit, counters.c.request_limit).where(
                    counters.c.provider == provider, counters.c.kind == kind, counters.c.key == key
                )
            )
        ).one()
        if (row.reserved_limit, row.request_limit) != (limit, requests):
            raise _Refused("LIMITS_CHANGED")

    async def _charge(
        self,
        session: AsyncSession,
        provider: str,
        kind: str,
        key: str,
        reserved: int,
        expected: int,
        now: datetime,
    ) -> None:
        where = and_(
            counters.c.provider == provider,
            counters.c.kind == kind,
            counters.c.key == key,
            counters.c.exhausted.is_(None),
            or_(
                counters.c.reserved_limit.is_(None),
                counters.c.reserved_used + reserved <= counters.c.reserved_limit,
            ),
            or_(
                counters.c.request_limit.is_(None),
                counters.c.requests + 1 <= counters.c.request_limit,
            ),
        )
        done = await session.execute(
            update(counters)
            .where(where)
            .values(
                reserved_used=counters.c.reserved_used + reserved,
                expected_used=counters.c.expected_used + expected,
                requests=counters.c.requests + 1,
                updated_at=now,
            )
        )
        if done.rowcount != 1:  # type: ignore[attr-defined]
            raise _Refused(f"{kind}_EXHAUSTED", (provider, kind, key))

    async def _wallet(
        self, session: AsyncSession, approval_id: str, limit: int, wallet: str, now: datetime
    ) -> None:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await session.execute(
            insert(approval_wallets)
            .values(approval_id=approval_id, address=wallet, added_at=now)
            .on_conflict_do_nothing()
        )
        count = (
            await session.execute(
                select(func.count())
                .select_from(approval_wallets)
                .where(approval_wallets.c.approval_id == approval_id)
            )
        ).scalar_one()
        if count > limit:
            raise _Refused("APPROVAL_WALLET_LIMIT")

    async def _after_refusal(
        self,
        refused: _Refused,
        approval_id: str,
        now: datetime,
        events: list[tuple[str, datetime, str]],
    ) -> None:
        """Record why, in its own transaction (the refused one rolled back)."""
        async with self.sessions.begin() as session:
            if refused.row is not None:
                provider, kind, key = refused.row
                await session.execute(
                    update(counters)
                    .where(
                        counters.c.provider == provider,
                        counters.c.kind == kind,
                        counters.c.key == key,
                    )
                    .where(counters.c.exhausted.is_(None))
                    .values(exhausted=refused.code, updated_at=now)
                )
            if refused.code == "APPROVAL_EXPIRED":
                await session.execute(
                    update(approvals)
                    .where(
                        approvals.c.approval_id == approval_id,
                        approvals.c.state == ApprovalState.ACTIVE,
                    )
                    .values(state=ApprovalState.EXPIRED, finished_at=now)
                )
        await self._events(events)

    async def _events(self, events: list[tuple[str, datetime, str]]) -> None:
        if not events:
            return
        async with self.sessions.begin() as session:
            for kind, watermark, detail in events:
                await session.execute(
                    clock_events.insert().values(
                        id=uuid4(),
                        kind=kind,
                        observed=self._now(),
                        watermark=watermark,
                        detail=detail,
                    )
                )

    # -- settling ------------------------------------------------------------

    async def settle(
        self,
        reservation_id: UUID,
        *,
        sent: bool,
        outcome: str,
        billed: int | None = None,
    ) -> str:
        """Close a reservation. Only a request proven not sent gives its credits back."""
        if billed is not None and billed < 0:
            raise ValueError("Billed credits cannot be negative")
        now = self._now()
        async with self.sessions.begin() as session:
            await self._plan(session)
            row = (
                await session.execute(
                    select(reservations)
                    .where(reservations.c.id == reservation_id)
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                raise ValueError("Unknown reservation")
            if row.state != "RESERVED":
                return str(row.state)  # settled once; a repeat changes nothing
            state = "SETTLED" if sent else "RELEASED"
            await session.execute(
                update(reservations)
                .where(reservations.c.id == reservation_id)
                .values(
                    state=state,
                    request_sent=sent,
                    outcome=outcome[:60],
                    billed=billed,
                    settled_at=now,
                )
            )
            if not sent:
                for kind, key in row.counter_keys:
                    await session.execute(
                        update(counters)
                        .where(
                            counters.c.provider == row.provider,
                            counters.c.kind == kind,
                            counters.c.key == key,
                        )
                        .values(
                            reserved_used=counters.c.reserved_used - row.reserved,
                            expected_used=counters.c.expected_used - row.expected,
                            requests=counters.c.requests - 1,
                            released=counters.c.released + row.reserved,
                            updated_at=now,
                        )
                    )
            return state

    # -- approvals -----------------------------------------------------------

    async def issue(self, spec: ApprovalSpec) -> None:
        """Record a one-time approval as ISSUED. Never re-issues an existing id."""
        if spec.approval_id in CONSUMED_APPROVALS:
            raise BudgetRefused("APPROVAL_CONSUMED")
        if not 0 < spec.max_duration_seconds <= 24 * 3600:
            raise ValueError("An approval lasts 1 s .. 24 h")
        if min(spec.wallet_limit, spec.request_limit, spec.credit_limit) < 0:
            raise ValueError("Approval caps cannot be negative")
        if not spec.methods:
            raise ValueError("An approval names its allowed methods")
        now = self._now()
        async with self.sessions.begin() as session:
            await self._plan(session)
            exists = (
                await session.execute(
                    select(approvals.c.state).where(approvals.c.approval_id == spec.approval_id)
                )
            ).one_or_none()
            if exists is not None:
                raise BudgetRefused(f"APPROVAL_EXISTS_{exists.state}")
            await session.execute(
                approvals.insert().values(
                    approval_id=spec.approval_id,
                    scope=spec.scope,
                    provider=spec.provider,
                    methods=sorted(set(spec.methods)),
                    max_duration_seconds=spec.max_duration_seconds,
                    wallet_limit=spec.wallet_limit,
                    request_limit=spec.request_limit,
                    credit_limit=spec.credit_limit,
                    starts_at=aware(spec.starts_at),
                    ends_at=aware(spec.ends_at),
                    state=ApprovalState.ISSUED,
                    issued_at=now,
                    issued_by=spec.issued_by,
                    provenance=dict(spec.provenance),
                )
            )
            await self._approval_event(session, spec.approval_id, "ISSUED", spec.issued_by, now)

    async def activate(self, approval_id: str, *, actor: str) -> datetime:
        """ISSUED → ACTIVE, once. Returns the fixed effective end.

        The activation time passes the clock watermark like a reservation: a
        clock set back is refused, so the effective end cannot be stretched."""
        if approval_id in CONSUMED_APPROVALS:
            raise BudgetRefused("APPROVAL_CONSUMED")
        now = self._now()
        events: list[tuple[str, datetime, str]] = []
        try:
            end = await self._activate(approval_id, actor=actor, now=now, events=events)
        except _Refused as refused:
            await self._events(events)
            raise BudgetRefused(refused.code) from None
        except BudgetRefused:
            await self._events(events)  # the clock audit survives a refused activation
            raise
        await self._events(events)
        return end

    async def _activate(
        self,
        approval_id: str,
        *,
        actor: str,
        now: datetime,
        events: list[tuple[str, datetime, str]],
    ) -> datetime:
        async with self.sessions.begin() as session:
            plan = await self._plan(session)
            await self._tick(session, plan, now, events)
            row = (
                await session.execute(
                    select(approvals)
                    .where(approvals.c.approval_id == approval_id)
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                raise BudgetRefused("APPROVAL_UNKNOWN")
            if row.state != ApprovalState.ISSUED:
                raise BudgetRefused(f"APPROVAL_{row.state}")
            if not _stored(row.starts_at) <= now < _stored(row.ends_at):
                raise BudgetRefused("APPROVAL_OUTSIDE_WINDOW")
            end = min(_stored(row.ends_at), now + timedelta(seconds=row.max_duration_seconds))
            await session.execute(
                update(approvals)
                .where(approvals.c.approval_id == approval_id)
                .values(state=ApprovalState.ACTIVE, activated_at=now, effective_end=end)
            )
            await self._approval_event(session, approval_id, "ACTIVATED", actor, now)
            return end

    async def finish(
        self, approval_id: str, *, actor: str, state: ApprovalState = ApprovalState.CONSUMED
    ) -> None:
        """ACTIVE → CONSUMED (or ISSUED/ACTIVE → REVOKED). Never back."""
        if state not in {ApprovalState.CONSUMED, ApprovalState.REVOKED}:
            raise ValueError("An approval finishes as CONSUMED or REVOKED")
        now = self._now()
        allowed = (
            {ApprovalState.ACTIVE}
            if state is ApprovalState.CONSUMED
            else {ApprovalState.ISSUED, ApprovalState.ACTIVE}
        )
        async with self.sessions.begin() as session:
            await self._plan(session)
            done = await session.execute(
                update(approvals)
                .where(
                    approvals.c.approval_id == approval_id,
                    approvals.c.state.in_([item.value for item in allowed]),
                )
                .values(state=state, finished_at=now)
            )
            if done.rowcount != 1:  # type: ignore[attr-defined]
                raise BudgetRefused("APPROVAL_NOT_FINISHABLE")
            await self._approval_event(session, approval_id, state.value, actor, now)

    async def _approval_event(
        self, session: AsyncSession, approval_id: str, event: str, actor: str, now: datetime
    ) -> None:
        await session.execute(
            approval_events.insert().values(
                id=uuid4(),
                approval_id=approval_id,
                event=event,
                at=now,
                actor=actor[:80],
                detail="",
            )
        )

    # -- reading -------------------------------------------------------------

    async def status(self) -> dict[str, Any]:
        now = self._now()
        async with self.sessions() as session:
            plan = await self._plan(session)
            rows = (await session.execute(select(counters).order_by(counters.c.kind))).all()
            watermark = (await session.execute(select(clock.c.watermark))).scalar_one()
            open_reservations = (
                await session.execute(
                    select(func.count())
                    .select_from(reservations)
                    .where(reservations.c.state == "RESERVED")
                )
            ).scalar_one()
            states = (
                await session.execute(select(approvals.c.approval_id, approvals.c.state))
            ).all()
            statements = (
                await session.execute(
                    select(billing_records).order_by(billing_records.c.recorded_at)
                )
            ).all()
            periods = (await session.execute(select(billing_periods))).all()
        running = {
            row.period_id for row in periods if _stored(row.starts_at) <= now < _stored(row.ends_at)
        }

        def is_current(row: Any) -> bool:
            """Whether the counter is the one today's reservations charge."""
            if row.kind == "DAY":
                return bool(row.key == _day(now))
            if row.kind == "MONTH":
                return bool(row.key == _month(now))
            if row.kind == "CONSUMER_DAY":
                return bool(str(row.key).startswith(f"{_day(now)}:"))
            if row.kind == "BILLING":
                return row.key in running
            return False  # an approval's counter: see `approvals` for its state

        return {
            "ledger_id": str(self.ledger_id),
            "plan": plan.document(),
            "watermark": _stored(watermark).isoformat(),
            "counters": [
                {
                    "kind": row.kind,
                    "key": row.key,
                    "reserved_limit": row.reserved_limit,
                    "reserved_used": int(row.reserved_used),
                    "expected_used": int(row.expected_used),
                    "requests": int(row.requests),
                    "released": int(row.released),
                    "exhausted": row.exhausted,
                    "current": is_current(row),
                }
                for row in rows
            ],
            "open_reservations": int(open_reservations),
            "approvals": {row.approval_id: row.state for row in states},
            "billing_periods": [
                {
                    "provider": row.provider,
                    "period_id": row.period_id,
                    "reserved_limit": int(row.reserved_limit),
                    "provider_plan_credits": int(row.provider_plan_credits),
                    "running": row.period_id in running,
                }
                for row in periods
            ],
            "billing_statements": [
                {
                    "period_id": row.period_id,
                    "credits_used": int(row.credits_used),
                    "basis": row.basis,
                    "provenance": row.provenance,
                }
                for row in statements
            ],
            "note": "Reserved credits are a cap, not a bill; billed figures are only what a "
            "provider record or an operator statement says.",
        }


__all__ = [
    "CONSUMED_APPROVALS",
    "HELIUS_FREE",
    "HELIUS_PERIOD_2026_12",
    "OPERATOR_STATEMENT_2026_12",
    "ApprovalSpec",
    "ApprovalState",
    "BillingPeriodSpec",
    "BillingStatement",
    "BudgetRefused",
    "Consumer",
    "LedgerPlan",
    "Reservation",
    "SharedBudget",
    "init_ledger",
    "record_billing_statement",
    "register_billing_period",
]
