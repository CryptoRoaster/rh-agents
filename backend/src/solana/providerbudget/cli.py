"""Commands of the shared provider budget ledger. No command calls a provider.

    uv run python -m src.solana.providerbudget.cli migrate
    uv run python -m src.solana.providerbudget.cli init --label L --confirm-new-ledger
    uv run python -m src.solana.providerbudget.cli status
    uv run python -m src.solana.providerbudget.cli approval --approval-id ID
    uv run python -m src.solana.providerbudget.cli issue-wallet-pilot-approval \
        --approval-id ID --confirm-approval-id ID --operator NAME --order ORDER \
        [--valid-minutes 120]
    uv run python -m src.solana.providerbudget.cli activate --approval-id ID \
        --confirm-approval-id ID --operator NAME
    uv run python -m src.solana.providerbudget.cli confirm-clock --stated-utc ISO --operator NAME
    uv run python -m src.solana.providerbudget.cli attest-clock --stated-utc ISO \
        --source TEXT --operator NAME
    uv run python -m src.solana.providerbudget.cli record-statement --credits-used N \
        --basis PROVIDER_DASHBOARD --as-of-utc ISO --operator NAME
    uv run python -m src.solana.providerbudget.cli issue-billing-renewal \
        --anchor-utc 2026-12-06T00:00:00+00:00 --reserved-limit 600000 \
        --confirm-policy-id RH_BILLING_RENEWAL_01 --operator NAME [--lead-days 3]
    uv run python -m src.solana.providerbudget.cli billing-renewal-status
    uv run python -m src.solana.providerbudget.cli renew-billing-period
    uv run python -m src.solana.providerbudget.cli revoke-billing-renewal \
        --confirm-policy-id RH_BILLING_RENEWAL_01 --operator NAME

Billing renewal (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02): the provider documents
no cycle anchor and no usage API, so the next billing period cannot be
verified. `issue-billing-renewal` records the operator's one-time, revocable
policy (`renewal.py`): from `--lead-days` before the running period ends, the
next calendar-month period from the anchor (UTC) is registered with the same
reserved cap, at most one ahead, never overlapping; each registration is an
audited approval event. It holds only while 31 ledger days at the unchanged
day cap stay below the plan's credits (620,000 < 1,000,000). Without the
policy a missing period pauses every paid call (the ledger refuses), as before.

The ledger database comes from `SOLANA_BUDGET_DATABASE_URL` (PostgreSQL; its
name must contain `solana` and `budget`, and never `wallet`, `copy` or
`replay`); every command but `migrate` and `init` also needs
`SOLANA_BUDGET_LEDGER_ID`, the id `init` printed, and refuses when the
database holds a different ledger.

Approvals: the only one this tool can issue is a **wallet graph pilot**
approval with the pilot's fixed caps (scope WALLET_GRAPH_PILOT, HELIUS_FREE,
the three read methods, ≤ 50 wallets, ≤ 450 requests, ≤ 5,000 reserved
credits, ≤ 30 min) — none of them is a parameter. Its id is either a
synthetic test id (`FIXTURE_…`) or names a wallet graph live order
(`RH_SOLANA_WALLET_GRAPH_LIVE_NN`); a live id additionally needs the same id
in `SOLANA_WALLET_GRAPH_OPERATOR_APPROVAL` (the operator's written approval),
typed again on the command line, an operator name and the order. Issuing and
activating are separate, recorded steps; an id is never issued twice, and the
approvals LIVE01 and LIVE02 used stay consumed. `init` creates the ledger
once; a second `init` on the same database is refused (a ledger is never
re-created or reset). `confirm-clock` records an operator's statement of the
current time after a long gap the ledger cannot vouch for (see `ledger.py`).
`attest-clock` records an operator's attestation of the host clock: the UTC
time read from an independent source (named in `--source`; never this host's
own clock) must match the host clock within 60 s. A check the operator may
make before a run; a real wallet pilot attests by itself
(`wallets.live run --stated-utc --clock-source --operator`), bound to its own
monotonic clock, and only then accepts answers without a provider `Date`.
`record-statement` records a usage figure for the running billing period as
read on the provider dashboard (or stated by the operator): an added record
with its time and provenance, never a counter and never a replacement of an
earlier statement (so nothing is counted twice).
Exit code 2: refused; 0: done.
"""

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.solana.providerbudget import renewal
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BillingStatement,
    BudgetRefused,
    SharedBudget,
    init_ledger,
    record_billing_statement,
)
from src.solana.providerbudget.persistence import (
    BudgetIsolationError,
    LedgerUnavailable,
    assert_budget_database,
    budget_url,
    migrate,
    pinned_ledger,
    schema_version,
)

REFUSED = 2
LIVE_ID: Final = re.compile(r"RH_SOLANA_WALLET_GRAPH_LIVE_[0-9]{2}")
FIXTURE_ID: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
OPERATOR_APPROVAL_ENV: Final = "SOLANA_WALLET_GRAPH_OPERATOR_APPROVAL"
PILOT_METHODS: Final = ("getMultipleAccounts", "getSignaturesForAddress", "getTransaction")
PILOT_CAPS: Final = {
    "wallet_limit": 50,
    "request_limit": 450,
    "credit_limit": 5_000,
    "max_duration_seconds": 1_800,
}
MAX_VALID_MINUTES: Final = 24 * 60
NAME: Final = re.compile(r"[A-Za-z0-9_.@ -]{1,60}")


def _checked_id(value: str, confirm: str, environ: Mapping[str, str]) -> str:
    if value != confirm:
        raise BudgetRefused("APPROVAL_ID_NOT_CONFIRMED")
    if value in RETIRED_APPROVALS:
        raise BudgetRefused("APPROVAL_CONSUMED")
    if LIVE_ID.fullmatch(value):
        if environ.get(OPERATOR_APPROVAL_ENV, "") != value:
            raise BudgetRefused("LIVE_APPROVAL_WITHOUT_OPERATOR_APPROVAL")
        return value
    if FIXTURE_ID.fullmatch(value):
        return value
    raise BudgetRefused("APPROVAL_ID_NOT_A_WALLET_GRAPH_PILOT")


def _name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise BudgetRefused("NAME_INVALID")
    return value


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.providerbudget.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    init = commands.add_parser("init")
    init.add_argument("--label", required=True)
    init.add_argument("--confirm-new-ledger", action="store_true", required=True)
    commands.add_parser("status")
    show = commands.add_parser("approval")
    show.add_argument("--approval-id", required=True)
    issue = commands.add_parser("issue-wallet-pilot-approval")
    issue.add_argument("--approval-id", required=True)
    issue.add_argument("--confirm-approval-id", required=True)
    issue.add_argument("--operator", required=True)
    issue.add_argument("--order", required=True)
    issue.add_argument("--valid-minutes", type=int, default=120)
    activate = commands.add_parser("activate")
    activate.add_argument("--approval-id", required=True)
    activate.add_argument("--confirm-approval-id", required=True)
    activate.add_argument("--operator", required=True)
    statement = commands.add_parser("record-statement")
    statement.add_argument("--credits-used", required=True, type=int)
    statement.add_argument(
        "--basis", required=True, choices=["PROVIDER_DASHBOARD", "OPERATOR_STATEMENT"]
    )
    statement.add_argument("--as-of-utc", required=True)
    statement.add_argument("--operator", required=True)
    confirm = commands.add_parser("confirm-clock")
    confirm.add_argument("--stated-utc", required=True)
    confirm.add_argument("--operator", required=True)
    attest = commands.add_parser("attest-clock")
    attest.add_argument("--stated-utc", required=True)
    attest.add_argument("--source", required=True)
    attest.add_argument("--operator", required=True)
    shares = commands.add_parser("reallocate-shares")
    for name in ("discovery", "wallet-intel", "atlas", "monitoring"):
        shares.add_argument(f"--{name}", required=True, type=int)
    shares.add_argument("--confirm-ledger-id", required=True)
    shares.add_argument("--operator", required=True)
    shares.add_argument("--order", required=True)
    renewal_issue = commands.add_parser(
        "issue-billing-renewal", help="the revocable billing period renewal policy (once)"
    )
    renewal_issue.add_argument("--anchor-utc", required=True)
    renewal_issue.add_argument("--reserved-limit", required=True, type=int)
    renewal_issue.add_argument("--lead-days", type=int, default=renewal.DEFAULT_LEAD_DAYS)
    renewal_issue.add_argument("--confirm-policy-id", required=True)
    renewal_issue.add_argument("--operator", required=True)
    renewal_revoke = commands.add_parser("revoke-billing-renewal")
    renewal_revoke.add_argument("--confirm-policy-id", required=True)
    renewal_revoke.add_argument("--operator", required=True)
    commands.add_parser("billing-renewal-status")
    commands.add_parser("renew-billing-period", help="register the next period if one is due")
    args = parser.parse_args(argv)
    engine = None
    try:
        engine = create_async_engine(budget_url(environ), pool_pre_ping=True)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with engine.begin() as connection:
            await assert_budget_database(connection)
            if args.command == "migrate":
                await migrate(connection)
                _print({"budget_schema_version": await schema_version(connection)})
                return 0
            version = await schema_version(connection)
            if version is None:
                raise LedgerUnavailable("The ledger schema is missing: run `migrate` first")
            if args.command == "reallocate-shares" and version < 2:
                raise LedgerUnavailable("Reallocation needs budget schema 2: run `migrate` first")
        if args.command == "init":
            ledger_id = await init_ledger(sessions, label=args.label, now=datetime.now(UTC))
            _print({"ledger_id": str(ledger_id), "pin_with": "SOLANA_BUDGET_LEDGER_ID"})
            return 0
        budget = SharedBudget(sessions, ledger_id=pinned_ledger(environ))
        if args.command == "approval":
            _print(await budget.approval(args.approval_id))
            return 0
        if args.command == "issue-wallet-pilot-approval":
            approval_id = _checked_id(args.approval_id, args.confirm_approval_id, environ)
            if not 1 <= args.valid_minutes <= MAX_VALID_MINUTES:
                raise BudgetRefused("VALIDITY_OUT_OF_RANGE")
            now = datetime.now(UTC)
            await budget.issue(
                ApprovalSpec(
                    approval_id=approval_id,
                    scope="WALLET_GRAPH_PILOT",
                    provider=HELIUS_FREE,
                    methods=PILOT_METHODS,
                    starts_at=now,
                    ends_at=now + timedelta(minutes=args.valid_minutes),
                    issued_by=_name(args.operator),
                    provenance={"order": _name(args.order), "operator": args.operator},
                    **PILOT_CAPS,
                )
            )
            _print(await budget.approval(approval_id))
            return 0
        if args.command == "activate":
            approval_id = _checked_id(args.approval_id, args.confirm_approval_id, environ)
            end = await budget.activate(approval_id, actor=_name(args.operator))
            _print({"approval_id": approval_id, "state": "ACTIVE", "effective_end": end})
            return 0
        if args.command == "record-statement":
            status = await budget.status()
            running = [item for item in status["billing_periods"] if item["running"]]
            if len(running) != 1:
                raise BudgetRefused("NO_SINGLE_RUNNING_BILLING_PERIOD")
            as_of = datetime.fromisoformat(args.as_of_utc)
            if as_of.tzinfo is None:
                raise BudgetRefused("AS_OF_NEEDS_A_TIME_ZONE")
            if not 0 <= args.credits_used <= int(running[0]["provider_plan_credits"]):
                raise BudgetRefused("CREDITS_USED_OUT_OF_RANGE")
            await record_billing_statement(
                sessions,
                BillingStatement(
                    provider=HELIUS_FREE,
                    period_id=running[0]["period_id"],
                    credits_used=args.credits_used,
                    basis=args.basis,
                    provenance={"operator": _name(args.operator), "command": "record-statement"},
                    as_of=as_of,
                ),
                now=datetime.now(UTC),
            )
            _print((await budget.status())["billing_statements"])
            return 0
        if args.command == "reallocate-shares":
            if args.confirm_ledger_id != str(budget.ledger_id):
                raise BudgetRefused("LEDGER_ID_NOT_CONFIRMED")
            reallocated = await budget.reallocate_shares(
                {
                    "DISCOVERY": args.discovery,
                    "WALLET_INTEL": args.wallet_intel,
                    "ATLAS": args.atlas,
                    "MONITORING": args.monitoring,
                },
                actor=_name(args.operator),
                order=_name(args.order),
            )
            _print(reallocated)
            return 0
        if args.command in ("issue-billing-renewal", "revoke-billing-renewal"):
            if args.confirm_policy_id != renewal.POLICY_ID:
                raise BudgetRefused("POLICY_ID_NOT_CONFIRMED")
        if args.command == "issue-billing-renewal":
            anchor = datetime.fromisoformat(args.anchor_utc)
            if anchor.tzinfo is None:
                raise BudgetRefused("ANCHOR_NEEDS_A_TIME_ZONE")
            periods = await renewal.registered_periods(budget)
            plan_credits = {int(p["provider_plan_credits"]) for p in periods} or {0}
            if len(plan_credits) != 1:
                raise BudgetRefused("PROVIDER_PLAN_AMBIGUOUS")
            try:
                spec = renewal.policy_spec(
                    provider=HELIUS_FREE,
                    anchor=anchor,
                    reserved_limit=args.reserved_limit,
                    provider_plan_credits=plan_credits.pop(),
                    issued_by=_name(args.operator),
                    now=datetime.now(UTC),
                    lead_days=args.lead_days,
                )
            except renewal.RenewalRefused as refused:
                raise BudgetRefused(refused.code) from None
            await budget.issue(spec)
            _print(await renewal.policy_record(budget))
            return 0
        if args.command == "revoke-billing-renewal":
            await budget.finish(
                renewal.POLICY_ID, actor=_name(args.operator), state=ApprovalState.REVOKED
            )
            _print(await budget.approval(renewal.POLICY_ID))
            return 0
        if args.command == "billing-renewal-status":
            now = datetime.now(UTC)
            info = await renewal.policy_record(budget)
            _print(
                {
                    **renewal.renewal_status(info, await renewal.registered_periods(budget), now),
                    "events": []
                    if info is None
                    else await budget.approval_events_of(renewal.POLICY_ID),
                }
            )
            return 0
        if args.command == "renew-billing-period":
            _print(await renewal.renew(budget, now=datetime.now(UTC)))
            return 0
        if args.command == "confirm-clock":
            stated = datetime.fromisoformat(args.stated_utc)
            done = await budget.confirm_clock(actor=_name(args.operator), stated=stated)
            _print({"watermark": done})
            return 0
        if args.command == "attest-clock":
            stated = datetime.fromisoformat(args.stated_utc)
            if stated.tzinfo is None:
                raise BudgetRefused("STATED_TIME_NEEDS_A_TIME_ZONE")
            attested = await budget.attest_clock(
                actor=_name(args.operator), stated=stated, source=args.source
            )
            _print(attested)
            return 0
        _print(await budget.status())
        return 0
    except (
        BudgetIsolationError,
        LedgerUnavailable,
        BudgetRefused,
        renewal.RenewalRefused,
        ValueError,
    ) as error:
        sys.stderr.write(f"REFUSED: {error}\n")
        return REFUSED
    except (OSError, SQLAlchemyError) as error:
        # Unreachable or failing database: fail closed, by type only.
        sys.stderr.write(f"REFUSED: LEDGER_UNREACHABLE ({type(error).__name__})\n")
        return REFUSED
    finally:
        if engine is not None:
            await engine.dispose()


def main() -> None:
    import os

    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()
