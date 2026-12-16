"""The one-time transaction-version diagnostic (RH-TRANSACTION-VERSION-RECOVERY-01).

    uv run python -m src.solana.live.version_probe plan --out FILE
    uv run python -m src.solana.live.version_probe issue --plan FILE --approval-id ID \\
        --starts-at UTC --ends-at UTC --issued-by NAME
    uv run python -m src.solana.live.version_probe activate --plan FILE --approval-id ID \\
        --confirm-approval-id ID --operator NAME
    uv run python -m src.solana.live.version_probe run --plan FILE --approval-id ID \\
        --confirm-live-provider-calls ID --identity-file PATH --out FILE \\
        --stated-utc UTC --clock-source TEXT --operator NAME
    uv run python -m src.solana.live.version_probe lock --approval-id ID --reason CODE
    uv run python -m src.solana.live.version_probe stop

What it asks, and nothing else: which transaction version the node refused
when PILOT03's reads ended in `-32015`, and what a transaction of that version
looks like in the `json` encoding the depth decoder reads. At most six
`getTransaction` requests, each against a signature that already exists in the
evidence (no discovery, no listing, no PumpPortal):

- `REPRODUCE_REFUSAL`: the signature PILOT03 itself was refused for, asked
  again exactly as PILOT03 asked (`maxSupportedTransactionVersion: 0`). The
  refusal names the version.
- `CAPTURE_FORMAT`: the same signature at `maxSupportedTransactionVersion: 1`:
  the real answer of that version.
- `TRADE_CROSS_CHECK`: pump.fun trades the LIVE observation captured from the
  program's logs (version-blind), asked at version 1. Each answer names its
  version; a trade the decoder reads must equal the logged one.

What protects it: the cost calibration's guards, unchanged (`calibration`'s
gate, exclusivity scan and ledger access; the wallet transport's
`GuardedTransport` and `HeliusProviderPort`, no retries; the external watchdog
bound to this process). One approval in the shared provider ledger, scope
`TRANSACTION_VERSION_DIAGNOSTIC`, `getTransaction` only, request cap = the
plan's requests (≤ 6), credit cap = requests × 10 (≤ 60); every request
reserves 10 credits first (consumer MONITORING) and is sent at most once, at
least one second after the previous one. A halt (429, auth, redirect, an
untrusted clock, a wrong response id) or any outcome the plan does not expect
stops the run and locks the approval; nothing is resumed.

The answers go to an owner-only file outside the repository. They are public
chain data; a fixture taken from them is committed only after review.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import func, select

from src.solana.live import calibration as cal
from src.solana.live.costs import HELIUS_RESERVED_CREDITS
from src.solana.providerbudget.ledger import (
    HELIUS_FREE,
    RETIRED_APPROVALS,
    ApprovalSpec,
    ApprovalState,
    BudgetRefused,
    Consumer,
    SharedBudget,
)
from src.solana.providerbudget.sql import reservations
from src.solana.wallets.analysis import ProviderHalt, ProviderUnavailable, RunStop
from src.solana.wallets.history import HistoryError, checked_signature

RULES: Final = "transaction-version-probe-v1"
PLAN_SCHEMA: Final = "rh-transaction-version-probe-plan/1"
SCOPE: Final = "TRANSACTION_VERSION_DIAGNOSTIC"
ORDER: Final = "RH-TRANSACTION-VERSION-RECOVERY-01"
APPROVAL_PATTERN: Final = re.compile(r"RH_SOLANA_VERSION_PROBE_[0-9]{2}")
FIXTURE_APPROVAL_PATTERN: Final = re.compile(r"FIXTURE_[A-Z0-9_]{1,60}")
COMMAND_MARKER: Final = "src.solana.live.version_probe"
METHOD: Final = "getTransaction"
METHODS: Final = (METHOD,)
MAX_REQUESTS: Final = 6
RESERVED_PER_REQUEST: Final = 10
MAX_RESERVED_CREDITS: Final = 60
MAX_WINDOW_SECONDS: Final = 1_800
RUN_SECONDS: Final = 300
MIN_SPACING_SECONDS: Final = 1.0  # at most one request per second
TRANSACTION_COMMITMENT: Final = "finalized"
CONSUMER: Final = Consumer.MONITORING
PURPOSES: Final = {
    # purpose: (maxSupportedTransactionVersion, the outcomes the plan expects)
    "REPRODUCE_REFUSAL": (0, frozenset({"REFUSED", "ANSWERED"})),
    "CAPTURE_FORMAT": (1, frozenset({"ANSWERED", "REFUSED"})),
    "TRADE_CROSS_CHECK": (1, frozenset({"ANSWERED", "REFUSED"})),
}
TRADE_SAMPLE: Final = 4
SEED: Final = "transaction-version-probe-01"
# Environment.
LIVE_CONFIRM_ENV: Final = "SOLANA_VERSION_PROBE_APPROVAL"
STATE_DIR_ENV: Final = "SOLANA_VERSION_PROBE_STATE_DIR"
REFUSED_SOURCE_ENV: Final = "SOLANA_VERSION_PROBE_REFUSED_URL"  # PILOT03 (read only)
TRADES_SOURCE_ENV: Final = "SOLANA_VERSION_PROBE_TRADES_URL"  # LIVE observation (read only)
STOP_FILE: Final = "STOP"
REFUSED: Final = 2
STOPPED: Final = 3

if RESERVED_PER_REQUEST * MAX_REQUESTS > MAX_RESERVED_CREDITS:  # pragma: no cover - static
    raise AssertionError("the request cap must fit the credit cap")
if HELIUS_RESERVED_CREDITS[METHOD] != RESERVED_PER_REQUEST:  # pragma: no cover - static
    raise AssertionError("the diagnostic reserves what the cost model reserves")


class ProbeRefused(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def run_token(run_id: str) -> str:
    return f"version-probe:{run_id}"


def _signature(value: str) -> str:
    try:
        return checked_signature(value)
    except HistoryError:
        raise ProbeRefused("PLAN_TARGET_NOT_A_SIGNATURE") from None


# -- the plan ----------------------------------------------------------------------


def limits_document() -> dict[str, Any]:
    return {
        "max_requests": MAX_REQUESTS,
        "reserved_per_request": RESERVED_PER_REQUEST,
        "max_reserved_credits": MAX_RESERVED_CREDITS,
        "max_window_seconds": MAX_WINDOW_SECONDS,
        "run_seconds": RUN_SECONDS,
        "min_spacing_seconds": MIN_SPACING_SECONDS,
        "retries": 0,
    }


def build_plan(
    refused: str,
    trades: Sequence[Mapping[str, Any]],
    *,
    run_id: str | None = None,
    source: Mapping[str, Any] | None = None,
    fixture: bool = False,
) -> dict[str, Any]:
    """The plan from signatures already in the evidence: the refused one twice,
    then `TRADE_SAMPLE` logged trades in seeded hash order (never at random)."""
    refused = _signature(refused)
    unique = {str(item["signature"]): item for item in trades}
    unique.pop(refused, None)
    ranked = sorted(unique, key=lambda sig: hashlib.sha256(f"{SEED}:{sig}".encode()).hexdigest())
    if len(ranked) < TRADE_SAMPLE:
        raise ProbeRefused("PLAN_NOT_ENOUGH_KNOWN_TRADES")
    probes: list[dict[str, Any]] = [
        {"purpose": "REPRODUCE_REFUSAL", "signature": refused, "max_supported_version": 0},
        {"purpose": "CAPTURE_FORMAT", "signature": refused, "max_supported_version": 1},
    ]
    for sig in ranked[:TRADE_SAMPLE]:
        item = unique[sig]
        probes.append(
            {
                "purpose": "TRADE_CROSS_CHECK",
                "signature": _signature(sig),
                "max_supported_version": 1,
                "logged": {
                    key: item.get(key)
                    for key in ("side", "trader", "mint", "base_raw", "quote_raw", "slot")
                },
            }
        )
    plan: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "rules": RULES,
        "order": ORDER,
        "run_id": run_id or str(uuid4()),
        "fixture": fixture,
        "provider": HELIUS_FREE,
        "consumer": CONSUMER.value,
        "method": METHOD,
        "commitment": TRANSACTION_COMMITMENT,
        "probes": probes,
        "limits": limits_document(),
        "source": dict(source or {}),
    }
    plan["digest"] = _digest(plan)
    verify_plan(plan, expect_fixture=fixture)
    return plan


def verify_plan(plan: Mapping[str, Any], *, expect_fixture: bool) -> dict[str, Any]:
    """The plan as it must be, or ProbeRefused (nothing is repaired)."""
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise ProbeRefused("PLAN_SCHEMA")
    body = {key: value for key, value in plan.items() if key != "digest"}
    if plan.get("digest") != _digest(body):
        raise ProbeRefused("PLAN_DIGEST_MISMATCH")
    if bool(plan.get("fixture")) != expect_fixture:
        raise ProbeRefused("PLAN_FIXTURE_MISMATCH")
    if plan.get("limits") != limits_document():
        raise ProbeRefused("PLAN_LIMITS_CHANGED")
    if plan.get("provider") != HELIUS_FREE or plan.get("consumer") != CONSUMER.value:
        raise ProbeRefused("PLAN_PROVIDER")
    if plan.get("method") != METHOD or plan.get("commitment") != TRANSACTION_COMMITMENT:
        raise ProbeRefused("PLAN_METHOD")
    try:
        UUID(str(plan.get("run_id")))
    except ValueError:
        raise ProbeRefused("PLAN_RUN_ID") from None
    probes = plan.get("probes")
    if not isinstance(probes, list) or not 1 <= len(probes) <= MAX_REQUESTS:
        raise ProbeRefused("PLAN_EXCEEDS_LIMITS")
    seen: set[tuple[str, int]] = set()
    for probe in probes:
        if not isinstance(probe, Mapping) or probe.get("purpose") not in PURPOSES:
            raise ProbeRefused("PLAN_PROBE_MALFORMED")
        version, _ = PURPOSES[str(probe["purpose"])]
        if probe.get("max_supported_version") != version:
            raise ProbeRefused("PLAN_PROBE_VERSION")
        signature = str(probe.get("signature"))
        if _signature(signature) != signature:
            raise ProbeRefused("PLAN_TARGET_NOT_CANONICAL")
        if (signature, version) in seen:
            raise ProbeRefused("PLAN_PROBES_NOT_DISTINCT")  # never the same question twice
        seen.add((signature, version))
    if len(probes) * RESERVED_PER_REQUEST > MAX_RESERVED_CREDITS:
        raise ProbeRefused("PLAN_EXCEEDS_LIMITS")
    return {"run_id": plan["run_id"], "digest": plan["digest"], "requests": len(probes)}


def save_private(value: Any, path: Path, *, repository: Path | None = None) -> Path:
    """Owner-only, never inside the repository, never over a file."""
    path = path.resolve()
    if repository is not None and path.is_relative_to(repository.resolve()):
        raise ProbeRefused("FILE_INSIDE_REPOSITORY")
    if path.exists() or path.is_symlink():
        raise ProbeRefused("FILE_EXISTS")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)
        handle.write("\n")
    return path


def load_plan(path: Path, *, expect_fixture: bool) -> dict[str, Any]:
    try:
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ProbeRefused("PLAN_FILE_NOT_PRIVATE")
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ProbeRefused("PLAN_UNREADABLE") from None
    verify_plan(plan, expect_fixture=expect_fixture)
    return dict(plan)


# -- the approval ------------------------------------------------------------------


def approval_id_for(value: str, *, simulated: bool) -> str:
    if value in RETIRED_APPROVALS:
        raise ProbeRefused("APPROVAL_CONSUMED")
    pattern = FIXTURE_APPROVAL_PATTERN if simulated else APPROVAL_PATTERN
    if not pattern.fullmatch(value):
        raise ProbeRefused("APPROVAL_ID_NOT_FOR_THIS_TRANSPORT")
    return value


def binding(plan: Mapping[str, Any], code_sha: str) -> dict[str, Any]:
    return {
        "order": ORDER,
        "rules": RULES,
        "code_sha": code_sha,
        "run_id": plan["run_id"],
        "plan_digest": plan["digest"],
        "consumer": CONSUMER.value,
        "requests": len(plan["probes"]),
        "limits": limits_document(),
    }


def probe_approval(
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    code_sha: str,
    starts_at: datetime,
    ends_at: datetime,
    issued_by: str,
) -> ApprovalSpec:
    verify_plan(plan, expect_fixture=bool(plan.get("fixture")))
    if not re.fullmatch(r"[0-9a-f]{40}", code_sha):
        raise ProbeRefused("CODE_SHA_INVALID")
    if not starts_at < ends_at:
        raise ProbeRefused("APPROVAL_WINDOW_INVALID")
    requests = len(plan["probes"])
    return ApprovalSpec(
        approval_id=approval_id,
        scope=SCOPE,
        provider=HELIUS_FREE,
        methods=METHODS,
        max_duration_seconds=MAX_WINDOW_SECONDS,
        wallet_limit=0,
        request_limit=requests,
        credit_limit=requests * RESERVED_PER_REQUEST,
        starts_at=starts_at,
        ends_at=ends_at,
        issued_by=issued_by,
        provenance=binding(plan, code_sha),
    )


def check_approval(
    info: Mapping[str, Any] | None,
    plan: Mapping[str, Any],
    *,
    code_sha: str,
    claim: str | None = None,
    expect_state: str = "ACTIVE",
) -> dict[str, Any]:
    """The ledger's approval is exactly the one bound to this code, run and plan."""
    if info is None:
        raise ProbeRefused("APPROVAL_UNKNOWN")
    if expect_state not in ("ACTIVE", "ISSUED"):
        raise ValueError("expect_state is ACTIVE or ISSUED")
    if info.get("approval_id") in RETIRED_APPROVALS:
        raise ProbeRefused("APPROVAL_RETIRED")
    if info["state"] != ApprovalState(expect_state):
        raise ProbeRefused(f"APPROVAL_{info['state']}")
    if info["scope"] != SCOPE:
        raise ProbeRefused("APPROVAL_SCOPE")
    if info["provider"] != HELIUS_FREE:
        raise ProbeRefused("APPROVAL_PROVIDER")
    if sorted(info["methods"]) != sorted(METHODS):
        raise ProbeRefused("APPROVAL_METHODS")
    requests = len(plan["probes"])
    if (
        info["request_limit"] != requests
        or info["credit_limit"] != requests * RESERVED_PER_REQUEST
        or info["request_limit"] > MAX_REQUESTS
        or info["credit_limit"] > MAX_RESERVED_CREDITS
        or info["max_duration_seconds"] > MAX_WINDOW_SECONDS
        or info["wallet_limit"] != 0
    ):
        raise ProbeRefused("APPROVAL_LIMITS")
    if info.get("provenance") != binding(plan, code_sha):
        raise ProbeRefused("APPROVAL_BINDING_MISMATCH")
    if expect_state == "ISSUED":
        return dict(info)
    activated, end = info.get("activated_at"), info.get("effective_end")
    if activated is None or end is None:
        raise ProbeRefused("APPROVAL_NOT_ACTIVATED")
    if (cal._aware(end) - cal._aware(activated)).total_seconds() > MAX_WINDOW_SECONDS:
        raise ProbeRefused("APPROVAL_WINDOW_TOO_LONG")
    claimed = info.get("claimed_by")
    if claimed is not None and claimed != claim:
        raise ProbeRefused("APPROVAL_CLAIMED_BY_ANOTHER_RUN")
    if info.get("reserved_requests", 0):
        raise ProbeRefused("APPROVAL_ALREADY_USED")  # the run happens once
    return dict(info)


async def approval_record(budget: SharedBudget, approval_id: str) -> dict[str, Any] | None:
    """The ledger's approval with its binding and how many reservations it already holds."""
    info = await cal.approval_record(budget, approval_id)
    if info is None:
        return None
    async with budget.sessions() as session:
        held = (
            await session.execute(
                select(func.count())
                .select_from(reservations)
                .where(reservations.c.approval_id == approval_id)
            )
        ).scalar_one()
    return {**info, "reserved_requests": int(held)}


# -- the run -----------------------------------------------------------------------


@dataclass
class ProbeResult:
    purpose: str
    signature: str
    max_supported_version: int
    outcome: str = "NOT_SENT"
    sent: bool = False
    refused_version: int | None = None
    answer_version: Any = None
    answer: Any = None
    exchange: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunResult:
    planned: int
    reserved: int = 0
    sent: int = 0
    stop_reason: str | None = None
    halted: bool = False
    started_at: str | None = None
    ended_at: str | None = None
    probes: list[ProbeResult] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "planned": self.planned,
            "reserved": self.reserved,
            "sent": self.sent,
            "reserved_credits": self.reserved * RESERVED_PER_REQUEST,
            "stop_reason": self.stop_reason,
            "halted": self.halted,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "probes": [
                {
                    "purpose": item.purpose,
                    "signature": item.signature,
                    "max_supported_version": item.max_supported_version,
                    "outcome": item.outcome,
                    "refused_version": item.refused_version,
                    "answer_version": item.answer_version,
                }
                for item in self.probes
            ],
        }


async def run_probes(
    budget: SharedBudget,
    port: Any,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    claim: str,
    gate: Callable[[], str | None],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> RunResult:
    """The plan's probes, serial, each reserved first, sent at most once."""
    probes = list(plan["probes"])
    result = RunResult(planned=len(probes))
    result.started_at = clock().isoformat()
    last_start: float | None = None
    for probe in probes:
        item = ProbeResult(
            purpose=str(probe["purpose"]),
            signature=str(probe["signature"]),
            max_supported_version=int(probe["max_supported_version"]),
        )
        result.probes.append(item)
        if (reason := gate()) is not None:
            result.stop_reason = reason
            break
        if last_start is not None:
            wait = MIN_SPACING_SECONDS - (monotonic() - last_start)
            if wait > 0:
                await sleep(wait)
        if (reason := await port.pace(gate)) is not None:
            result.stop_reason = reason
            break
        try:
            reservation = await budget.reserve(
                consumer=CONSUMER,
                approval_id=approval_id,
                method=METHOD,
                reserved=RESERVED_PER_REQUEST,
                expected=cal.expected_credits(METHOD),
                claim=claim,
            )
        except BudgetRefused as refused:
            result.stop_reason = f"BUDGET:{refused.code}"[:60]
            break
        result.reserved += 1
        before = port.attempts
        halt: str | None = None
        try:
            if (reason := gate()) is not None:
                raise RunStop(reason)  # closed while the ledger answered: never sent
            port.arm(METHOD)
            last_start = monotonic()
            outcome, value = await port.versioned_transaction(
                item.signature,
                commitment=TRANSACTION_COMMITMENT,
                max_supported_version=item.max_supported_version,
            )
            item.outcome = outcome
            if outcome == "REFUSED":
                item.refused_version = value
            elif outcome == "ANSWERED":
                item.answer = value
                item.answer_version = value.get("version", "MISSING")
        except ProviderHalt as error:
            item.outcome = str(getattr(error, "outcome", None) or error.reason)[:60]
            halt = error.reason
        except RunStop as error:
            item.outcome = f"NOT_SENT:{error.reason}"[:60]
            result.stop_reason = error.reason
        except ProviderUnavailable as error:
            item.outcome = str(getattr(error, "outcome", None) or error)[:60]
        finally:
            port.disarm()
        sent = port.attempts != before
        item.sent = sent
        if not sent and not item.outcome.startswith("NOT_SENT"):
            item.outcome = f"NOT_SENT:{item.outcome}"[:60]
        settled = item.outcome if item.outcome != "REFUSED" else "RPC_-32015"
        await budget.settle(reservation.id, sent=sent, outcome=settled[:60])
        exchange = port.last_exchange if sent else None
        if isinstance(exchange, Mapping):
            item.exchange = {
                key: exchange.get(key)
                for key in ("category", "http_status", "response_bytes", "provider_clock")
            }
        if sent:
            result.sent += 1
        if halt is not None:
            result.stop_reason, result.halted = halt, True
            break
        if result.stop_reason is not None:
            break
        _, expected = PURPOSES[item.purpose]
        if item.outcome not in expected:
            # Anything the plan did not expect stops the run: no second try.
            result.stop_reason = f"UNEXPECTED:{item.outcome}"[:60]
            break
    result.ended_at = clock().isoformat()
    return result


def _state_dir(environ: Mapping[str, str]) -> Path:
    value = environ.get(STATE_DIR_ENV, "").strip()
    if not value or not Path(value).is_absolute() or not Path(value).is_dir():
        raise ProbeRefused(f"{STATE_DIR_ENV} must name an existing absolute directory")
    path = Path(value)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProbeRefused("STATE_DIR_NOT_PRIVATE")
    return path


async def run_live(
    context: Any,
    plan: Mapping[str, Any],
    *,
    approval_id: str,
    simulated: bool,
    environ: Mapping[str, str],
    identity_file: Path | None,
    inner: Any = None,
    exclusivity_check: Callable[[], bool] | None = None,
    lock_factory: Callable[[Any, str], Any] | None = None,
    clock: Callable[[], datetime] | None = None,
    clock_statement: Any = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> dict[str, Any]:
    """Everything before the first request, then the probes, then the lock if stopped."""
    from src.solana.live.codeversion import code_version
    from src.solana.wallets.helius import (
        GuardedTransport,
        HeliusEndpoint,
        HeliusProviderPort,
        load_key,
    )
    from src.solana.wallets.live import Refused, advisory_lock, host_clock_evidence

    if not simulated and (
        inner is not None
        or exclusivity_check is not None
        or lock_factory is not None
        or clock is not None
    ):
        raise ProbeRefused("SIMULATION_HOOKS_ON_A_REAL_RUN")
    wall = clock or (lambda: datetime.now(UTC))
    budget = context.budget
    code_sha = str(environ.get(cal.CODE_SHA_ENV, "")) if simulated else code_version(environ)
    token = run_token(str(plan["run_id"]))
    info = check_approval(
        await approval_record(budget, approval_id), plan, code_sha=code_sha, claim=token
    )
    key_file = cal._key_file(environ)
    if exclusivity_check is None:
        if simulated:
            raise ProbeRefused("SIMULATED_RUN_NEEDS_AN_EXCLUSIVITY_STUB")
        exclusivity_check = lambda: bool(cal.exclusive_now(key_file)["exclusive"])  # noqa: E731
    if not exclusivity_check():
        raise ProbeRefused("NOT_EXCLUSIVE")
    state = _state_dir(environ)
    if (state / STOP_FILE).exists():
        raise ProbeRefused("STOP_FILE_PRESENT")
    try:
        attestation = await host_clock_evidence(
            budget, required=not simulated, statement=clock_statement
        )
    except Refused as refused:
        raise ProbeRefused(str(refused).split(":", 1)[0]) from None
    take_lock = lock_factory or advisory_lock
    async with take_lock(context.engine, "LEDGER"):
        if info.get("claimed_by") is None:
            await budget.claim(approval_id, run_token=token, actor="version-probe")
        now = wall()
        remaining = (cal._aware(info["effective_end"]) - now).total_seconds() - 30.0
        seconds = max(0.0, min(float(RUN_SECONDS), remaining))
        if seconds <= 0:
            raise ProbeRefused("APPROVAL_WINDOW_ENDING")
        started = time.monotonic()
        if identity_file is not None:
            from src.solana.live.deadlines import RunDeadlines
            from src.solana.live.watchdog import write_identity

            write_identity(
                identity_file,
                RunDeadlines.build(now, approved_seconds=seconds, local_drain_limit_seconds=30),
                approval_id,
                marker=COMMAND_MARKER,
            )
        elif not simulated:
            raise ProbeRefused("WATCHDOG_IDENTITY_REQUIRED")
        gate = cal.Gate(started + seconds, state, exclusivity_check)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, gate.stopped.set)
        if simulated:
            if inner is None:
                raise ProbeRefused("SIMULATED_RUN_NEEDS_A_TRANSPORT")
            endpoint = HeliusEndpoint("simulated-not-a-key-0000")
        else:
            endpoint = load_key(key_file)
            from src.solana.wallets.live import _quiet_transport_logs

            _quiet_transport_logs()
            from src.solana.live import net  # the network, only past every check above

            inner = net.HttpxPort()
        transport = GuardedTransport(
            inner,
            endpoint,
            clock=wall,
            host_clock_attested=attestation is not None,
            attested_until=None if attestation is None else attestation["attested_until"],
        )
        port = HeliusProviderPort(
            transport,
            endpoint,
            max_requests=len(plan["probes"]),
            duration_seconds=max(1, int(seconds)),
            window_closed=gate,
        )
        try:
            result = await run_probes(
                budget,
                port,
                plan,
                approval_id=approval_id,
                claim=token,
                gate=gate,
                clock=wall,
                sleep=sleep,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await cal.lock(budget, approval_id, actor="version-probe-crash")
            raise
        finally:
            aclose = getattr(inner, "aclose", None)
            if callable(aclose):
                await aclose()
        if result.stop_reason is not None:
            state_after = await cal.lock(budget, approval_id, actor="version-probe-stop")
        else:
            state_after = await cal.finish(budget, approval_id, actor="version-probe-done")
    return {
        "result": result,
        "http_attempts": transport.attempts,
        "approval_state_after": state_after,
        "transport": "simulated" if simulated else "helius",
    }


# -- the plan's sources (read only) ------------------------------------------------


async def _sources(
    refused_url: str, trades_url: str
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """The PILOT03 signature proven refused, and the LIVE observation's logged trades."""
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    async def read(url: str, query: str) -> list[Any]:
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                rows = list((await connection.execute(text(query))).mappings())
                await connection.rollback()
        finally:
            await engine.dispose()
        return rows

    # A funding search reads the oldest `funding_transactions` (2) entries of a
    # complete history page; two refusals and nothing read means both were
    # refused, the oldest signature among them.
    found = await read(
        refused_url,
        "SELECT oldest_signature, detail FROM solana_discovery.solana_wallet_funding "
        "WHERE coverage = 'FUNDING_UNREADABLE' AND history_complete",
    )
    proven = [
        str(row["oldest_signature"])
        for row in found
        if row["detail"].get("transactions_read") == []
        and row["detail"].get("transactions_refused") == ["RPC_-32015", "RPC_-32015"]
    ]
    if len(proven) != 1:
        raise ProbeRefused("SOURCE_REFUSED_SIGNATURE_NOT_UNIQUE")
    rows = await read(
        trades_url,
        "SELECT signature, side, trader, base_raw, slot, payload "
        "FROM solana_discovery.solana_trades WHERE payload->'evidence'->>'carrier' = 'LOG_DATA'",
    )
    trades = [
        {
            "signature": str(row["signature"]),
            "side": str(row["side"]),
            "trader": str(row["trader"]),
            "mint": row["payload"].get("mint"),
            "base_raw": str(row["base_raw"]),
            "quote_raw": str(row["payload"].get("quote_raw")),
            "slot": int(row["slot"]),
        }
        for row in rows
    ]
    source = {
        "refused_database": str(make_url(refused_url).database),
        "refused_rule": "solana_wallet_funding FUNDING_UNREADABLE, 2 of 2 oldest refused",
        "trades_database": str(make_url(trades_url).database),
        "trades_known": len(trades),
        "selection": f"seeded sha256 order ({SEED}) over logged trades (no discovery)",
    }
    return proven[0], trades, source


# -- command line ----------------------------------------------------------------------


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, indent=1, sort_keys=True, default=str) + "\n")


async def run(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(prog="src.solana.live.version_probe")
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan")
    make.add_argument("--out", required=True, type=Path)
    issue = commands.add_parser("issue")
    issue.add_argument("--plan", required=True, type=Path)
    issue.add_argument("--approval-id", required=True)
    issue.add_argument("--starts-at", required=True)
    issue.add_argument("--ends-at", required=True)
    issue.add_argument("--issued-by", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--plan", required=True, type=Path)
    activate.add_argument("--approval-id", required=True)
    activate.add_argument("--confirm-approval-id", required=True)
    activate.add_argument("--operator", required=True)
    go = commands.add_parser("run")
    go.add_argument("--plan", required=True, type=Path)
    go.add_argument("--approval-id", required=True)
    go.add_argument("--confirm-live-provider-calls", default=None)
    go.add_argument("--identity-file", required=True, type=Path)
    go.add_argument("--out", required=True, type=Path)
    go.add_argument("--stated-utc", required=True, help="time read from an independent source")
    go.add_argument("--clock-source", required=True)
    go.add_argument("--operator", required=True)
    locked = commands.add_parser("lock")
    locked.add_argument("--approval-id", required=True)
    locked.add_argument("--reason", required=True)
    commands.add_parser("stop")
    args = parser.parse_args(argv)
    from src.solana.live.codeversion import REPOSITORY, CodeVersionRefused, code_version
    from src.solana.providerbudget.persistence import BudgetIsolationError, LedgerUnavailable
    from src.solana.wallets.helius import KeyFileRefused

    context: Any = None
    try:
        if args.command == "stop":
            state_dir = _state_dir(environ)
            (state_dir / STOP_FILE).touch()
            _print({"stop_file": str(state_dir / STOP_FILE)})
            return 0
        if args.command == "plan":
            refused_url = environ.get(REFUSED_SOURCE_ENV, "").strip()
            trades_url = environ.get(TRADES_SOURCE_ENV, "").strip()
            if not refused_url or not trades_url:
                raise ProbeRefused(f"{REFUSED_SOURCE_ENV} and {TRADES_SOURCE_ENV} must be set")
            refused, trades, source = await _sources(refused_url, trades_url)
            plan = build_plan(refused, trades, source=source)
            path = save_private(plan, args.out, repository=REPOSITORY)
            _print({"plan": str(path), **verify_plan(plan, expect_fixture=False)})
            return 0
        context = await cal._open_ledger(environ)
        budget = context.budget
        if args.command == "lock":
            approval_id_for(args.approval_id, simulated=False)
            state = await cal.lock(budget, args.approval_id, actor=f"lock:{args.reason}"[:60])
            _print({"approval_id": args.approval_id, "state": state})
            return 0
        approval_id = approval_id_for(args.approval_id, simulated=False)
        plan = load_plan(args.plan, expect_fixture=False)
        if args.command == "issue":
            spec = probe_approval(
                plan,
                approval_id=approval_id,
                code_sha=code_version(environ),
                starts_at=cal._utc(args.starts_at),
                ends_at=cal._utc(args.ends_at),
                issued_by=args.issued_by[:80],
            )
            await budget.issue(spec)
            _print({"issued": approval_id, "binding": dict(spec.provenance)})
            return 0
        if args.command == "activate":
            if args.confirm_approval_id != approval_id:
                raise ProbeRefused("APPROVAL_ID_NOT_CONFIRMED")
            check_approval(
                await approval_record(budget, approval_id),
                plan,
                code_sha=code_version(environ),
                expect_state="ISSUED",
            )
            end = await budget.activate(approval_id, actor=args.operator[:60])
            _print({"approval_id": approval_id, "state": "ACTIVE", "effective_end": end})
            return 0
        # run
        if (
            args.confirm_live_provider_calls != approval_id
            or environ.get(LIVE_CONFIRM_ENV, "") != approval_id
        ):
            raise ProbeRefused("LIVE_CALLS_NOT_CONFIRMED")
        out = args.out.resolve()
        if out.is_relative_to(REPOSITORY.resolve()) or out.exists():
            raise ProbeRefused("OUT_FILE_REFUSED")  # checked before anything is sent
        from src.solana.wallets.live import ClockStatement

        outcome = await run_live(
            context,
            plan,
            approval_id=approval_id,
            simulated=False,
            environ=environ,
            identity_file=args.identity_file,
            clock_statement=ClockStatement(
                stated=cal._utc(args.stated_utc),
                source=args.clock_source[:80],
                operator=args.operator[:60],
            ),
        )
        result: RunResult = outcome["result"]
        save_private(
            {"plan_digest": plan["digest"], "probes": [item.as_dict() for item in result.probes]},
            out,
            repository=REPOSITORY,
        )
        _print({**{k: v for k, v in outcome.items() if k != "result"}, **result.summary()})
        return STOPPED if result.stop_reason else 0
    except (
        ProbeRefused,
        cal.CalibrationRefused,
        BudgetRefused,
        LedgerUnavailable,
        BudgetIsolationError,
        CodeVersionRefused,
        KeyFileRefused,
    ) as error:
        code = getattr(error, "code", None) or str(error)
        sys.stderr.write(f"REFUSED: {code}\n")
        return REFUSED
    except OSError as error:
        sys.stderr.write(f"REFUSED: {type(error).__name__}\n")
        return REFUSED
    finally:
        if context is not None:
            await context.engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(run(sys.argv[1:], os.environ)))


if __name__ == "__main__":
    main()


__all__ = [
    "APPROVAL_PATTERN",
    "COMMAND_MARKER",
    "MAX_REQUESTS",
    "PURPOSES",
    "ProbeRefused",
    "ProbeResult",
    "RunResult",
    "build_plan",
    "check_approval",
    "probe_approval",
    "run_live",
    "run_probes",
    "verify_plan",
]
