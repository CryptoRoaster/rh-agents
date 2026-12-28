"""The observation's only way to provider credits: one approval per part and UTC day.

`<series>_S<YYYYMMDD>` for security readings, `<series>_O<YYYYMMDD>` for the
observation, consumer MONITORING. Each is limited to what the activation still
allows that day, so a restart (which continues with `...R2`) neither ends the
day nor adds to it. The operation's own record is checked before every
reservation: revoked or expired means nothing more is reserved. The ledger's
day, month, billing and consumer limits apply on top, as for everyone.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    Reservation,
    SharedBudget,
)
from src.solana.wallets.observe import policy
from src.solana.wallets.operation import MAX_DAY_APPROVALS, continued_id, next_midnight, number_of

if TYPE_CHECKING:
    from src.solana.wallets.enrichseries import Controller

OPERATOR: Final = "wallet-observation"
PARTS: Final[dict[str, tuple[str, str, tuple[str, ...]]]] = {
    "security": ("S", "WALLET_SECURITY_DAY", ("getMultipleAccounts", "getTokenLargestAccounts")),
    "observation": ("O", "WALLET_OBSERVE_DAY", ("getMultipleAccounts", "websocket")),
}


class DayGate:
    """Reserve and settle one part's credits under the controller's operation."""

    def __init__(self, controller: Controller, part: str, limit: Callable[[], int]) -> None:
        self.controller, self.part, self.limit = controller, part, limit
        self.letter, self.scope, self.methods = PARTS[part]
        self.refusal: str | None = None
        self.used = 0  # reserved today, as last read

    def day_id(self, now: datetime) -> str:
        return f"{self.controller.series_id}_{self.letter}{now:%Y%m%d}"

    async def _day(self, budget: SharedBudget, now: datetime) -> list[tuple[int, dict[str, Any]]]:
        day_id = self.day_id(now)
        rows = await budget.approvals_with_prefix(day_id)
        return sorted(
            ((number_of(day_id, str(r["approval_id"])), dict(r)) for r in rows),
            key=lambda item: item[0],
        )

    async def _series_stands(self, budget: SharedBudget, now: datetime) -> bool:
        from src.solana.wallets.enrichseries import SeriesRefused, approval_record, check_series

        try:
            check_series(
                await approval_record(budget, self.controller.series_id),
                code_sha=self.controller.code_sha,
                now=now,
            )
        except SeriesRefused as refused:
            self.refusal = refused.code
            return False
        return True

    async def _used(self, budget: SharedBudget, days: list[tuple[int, dict[str, Any]]]) -> int:
        status = await budget.status()
        counted = {
            str(c["key"]): int(c["reserved_used"])
            for c in status["counters"]
            if str(c["kind"]) == "APPROVAL"
        }
        return sum(counted.get(str(row["approval_id"]), 0) for _, row in days)

    async def room(self) -> int:
        """Credits this part may still reserve now; nothing is reserved here."""
        now = self.controller.clock()
        budget = self.controller.budget_factory()
        try:
            self.used = await self._used(budget, await self._day(budget, now))
        except BudgetRefused as refused:
            self.refusal = refused.code
            return 0
        limit = self.limit()
        left = min(limit, policy.paced(limit, now)) - self.used
        if left < 2:  # not even one complete reading
            self.refusal = "DAY_LIMIT" if limit - self.used < 2 else "PACED"
        return max(0, left)

    async def reserve(self, method: str, credits: int) -> tuple[SharedBudget, Reservation] | None:
        """A reservation, or None with `refusal` saying why not now."""
        now = self.controller.clock()
        limit = self.limit()
        if limit <= 0:
            self.refusal = "NOT_ACTIVATED"
            return None
        budget = self.controller.budget_factory()
        if not await self._series_stands(budget, now):
            return None
        try:
            days = await self._day(budget, now)
            if any(row["state"] == ApprovalState.REVOKED for _, row in days):
                self.refusal = "DAY_REVOKED"
                return None
            self.used = await self._used(budget, days)
            if self.used + credits > limit:
                self.refusal = "DAY_LIMIT"
                return None
            if self.used + credits > policy.paced(limit, now):
                self.refusal = "PACED"
                return None
            approval_id = await self._approval(budget, days, now, limit - self.used)
            if approval_id is None:
                self.refusal = "DAY_APPROVAL_NOT_ACTIVE"
                return None
            reservation = await budget.reserve(
                consumer=Consumer.MONITORING,
                approval_id=approval_id,
                method=method,
                reserved=credits,
                expected=credits,
            )
        except BudgetRefused as refused:
            self.refusal = refused.code
            return None
        self.refusal = None
        self.used += credits
        return budget, reservation

    async def _approval(
        self,
        budget: SharedBudget,
        days: list[tuple[int, dict[str, Any]]],
        now: datetime,
        left: int,
    ) -> str | None:
        from src.solana.wallets.enrichseries import ORDER

        number, info = days[-1] if days else (1, None)
        if info is not None and info["state"] == ApprovalState.CONSUMED:
            number, info = number + 1, None
        if number > MAX_DAY_APPROVALS:
            return None
        approval_id = continued_id(self.day_id(now), number)
        if info is None:
            ends = next_midnight(now)
            await budget.issue(
                ApprovalSpec(
                    approval_id=approval_id,
                    scope=self.scope,
                    provider=HELIUS_FREE,
                    methods=self.methods,
                    max_duration_seconds=max(1, int((ends - now).total_seconds())),
                    wallet_limit=0,
                    request_limit=left,
                    credit_limit=left,
                    starts_at=now,
                    ends_at=ends,
                    issued_by=OPERATOR,
                    provenance={
                        "series": self.controller.series_id,
                        "day": now.date().isoformat(),
                        "order": ORDER,
                        "policy": policy.POLICY,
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

    async def settle(
        self, handle: tuple[SharedBudget, Reservation], *, sent: bool, outcome: str
    ) -> None:
        budget, reservation = handle
        with contextlib.suppress(BudgetRefused, ValueError):
            await budget.settle(reservation.id, sent=sent, outcome=outcome[:60])

    async def close(self) -> None:
        """At the controller's end no approval of it stays open."""
        budget = self.controller.budget_factory()
        with contextlib.suppress(BudgetRefused, ValueError):
            for _, info in await self._day(budget, self.controller.clock()):
                if info["state"] == ApprovalState.ACTIVE:
                    await budget.finish(str(info["approval_id"]), actor=OPERATOR)
