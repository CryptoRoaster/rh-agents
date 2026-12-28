"""Incremental, budgeted wallet analysis over a provider port. No provider client here.

A run takes a bounded list of wallets (primary creators) and, per wallet:

1. reads what the memory already holds (checkpoint, listed signatures,
   cached transactions) and only asks for what is new or missing:
   newer signatures (`until` the newest known), older ones (`before` the oldest
   read) while the profile allows pages, and known gaps;
2. decodes up to the profile's number of listed transactions — from the
   **global transaction cache** when any wallet's analysis already fetched
   them (one fetch per transaction, never one per wallet);
3. records each decoded transaction as on-chain evidence and the wallet
   relations it proves as edges (`decoder.wallet_edges`);
4. updates the checkpoint in the same transaction as the data, so a restart
   continues where it stopped (idempotent: every row has a deterministic key);
5. follows at most `max_funders_followed` funders one hop (never recursively),
   skipping services, potential hubs and non-system accounts.

Every provider request passes `BudgetedPort`: reserved in the shared ledger
before it is sent, settled after. A refusal (budget, approval, clock) stops
the run cleanly: the wallet is marked ANALYSIS_BUDGET_EXHAUSTED and every
wallet not reached is reported as such — nothing is silently skipped. No
retry loop exists: a failing wallet counts an attempt (consecutive failures;
a successful pass resets the count); after the profile's attempts it is not
asked again. A transaction that cannot be decoded is marked as such and not
fetched again; the history stays PARTIAL. There is exactly one provider port
per run: no fallback to another provider.

Real and fixture data never steer each other: a run only touches wallets,
checkpoints, listed signatures and cached transactions of its own kind, and
a real run ignores synthetic service labels. A real run refuses a memory that
holds any synthetic analysis data at all (`FIXTURE_DATA_IN_REAL_MEMORY`).

Hardening for live use (RH_SOLANA_WALLET_GRAPH_LIVE_READY_01):

- the run **claims** its ledger approval (one run token; no other process can
  spend it) and consumes it at the end;
- the deadline is the earlier of the profile's duration and the approval's
  absolute end, measured on the monotonic clock from the run's start; no
  request is reserved or sent after it (checked again after the ledger
  answered: a request reserved but not sent is released);
- every request is written to the run's audit **as it happens** (before it is
  settled), so a crash leaves every sent request recorded;
- a port that counts its HTTP attempts tells sent from not sent: only a
  request that provably never reached the transport gives its credits back;
- a run analyses at most `max_total_addresses` distinct addresses, funders
  included;
- a transaction whose slot contradicts the signature listing is a provider
  fault, never evidence; a transaction cache collision between real and
  synthetic data is counted, never silent.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.providerbudget.ledger import BudgetRefused, Consumer, SharedBudget
from src.solana.wallets.address import AddressKind, canonical
from src.solana.wallets.decoder import (
    DECODER_VERSION,
    STRONG,
    SYSTEM_PROGRAM,
    DecodedTransaction,
    DecodeError,
    decode,
    wallet_edges,
)
from src.solana.wallets.history import (
    EXPECTED,
    RESERVED,
    AnalysisProfile,
    Coverage,
    HistoryError,
    SignatureInfo,
    choose_transactions,
    coverage_of,
    parse_page,
)
from src.solana.wallets.rules import CHAIN, EvidenceType, Finality, Relation, canonical_json, digest
from src.solana.wallets.sql import (
    analysis_checkpoints,
    analysis_queue,
    analysis_runs,
    edges,
    provider_calls,
    transport_diagnostics,
    tx_cache,
    wallet_signatures,
    wallets,
)
from src.solana.wallets.store import (
    EdgeSpec,
    EvidenceSpec,
    SourceSpec,
    _insert,
    account_kind,
    add_edge,
    add_evidence,
    ensure_source,
    insert_ignore,
    service_addresses,
)

MAX_WINDOWS: Final = 50  # page reads kept per checkpoint (most recent)
HUB_FAN_OUT: Final = 100  # a funder with more outgoing value edges is a potential hub
EVIDENCE_TRANSFERS: Final = 20  # transfers kept in one evidence row's content (at most)
AUDIT_OUTCOME_CHARS: Final = 40  # = provider_calls.outcome (a test holds them equal)
STOP_REASON_CHARS: Final = 60  # = analysis_runs.stop_reason
# A gate's reason travels as a plain upper-case code (STOP_REQUESTED,
# EXCLUSIVITY_LOST, TIME_LIMIT, ...): never free text, which could carry a
# path, a URL or a key into the audit and the run's stop reason.
_STOP_CODE: Final = re.compile(r"[A-Z][A-Z0-9_]{0,39}")
EVIDENCE_BYTES: Final = 3_500  # below the store's 4096-byte content bound, with room
MAX_GAPS: Final = 20  # known gaps kept per checkpoint; beyond, the two newest merge
MAX_EVIDENCE_PARTS: Final = 32  # evidence rows per transaction; transfers beyond make no edge
LOCAL_FINISH_LIMIT_SECONDS: Final = 60.0  # local closing work, apart from the provider window
# Coverages of a history that was read in part: analysed, but not completely.
PARTIAL_COVERAGE: Final = frozenset(
    {Coverage.HISTORY_PARTIAL.value, Coverage.HISTORY_TRUNCATED.value}
)
VALUE_RELATIONS: Final = (
    Relation.FUNDING_PROVEN.value,
    Relation.SOL_TRANSFER.value,
    Relation.TOKEN_TRANSFER.value,
)


class ProviderUnavailable(RuntimeError):
    """The provider did not answer usably; the wallet counts an attempt."""


UNSUPPORTED_TRANSACTION_VERSION: Final = "UNSUPPORTED_TRANSACTION_VERSION"


class UnsupportedTransactionVersion(ProviderUnavailable):
    """The provider holds the transaction, in a version newer than the reader
    declares (JSON-RPC -32015 to `getTransaction`). Not a provider outage: that
    one transaction is set aside as a coverage gap (`decode_error`), the
    wallet's history stays partial, and nothing is asked again."""


class RunStop(Exception):
    """The run stops here, cleanly: time, a stop request or a provider halt."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def stop_code(value: object, default: str) -> str:
    """`value` if it is a plain stop code (at most 40 characters), else `default`."""
    return value if isinstance(value, str) and _STOP_CODE.fullmatch(value) else default


class ProviderHalt(RunStop):
    """The provider (or the transport guard) says stop: rate limited, refused
    credentials, a clock or answer that cannot be trusted. No wallet is asked
    again in this run, and nothing is retried automatically."""


class AnalysisRefused(RuntimeError):
    """The run does not start: the memory or its inputs are not fit for it."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ProviderPort(Protocol):
    async def signatures(
        self, address: str, *, before: str | None, until: str | None, limit: int
    ) -> object: ...

    async def transaction(self, signature: str, *, commitment: str) -> Mapping[str, Any] | None: ...

    async def multiple_accounts(self, addresses: Sequence[str]) -> Sequence[object]: ...


@dataclass
class CallRecord:
    address: str | None
    method: str
    reservation_id: UUID | None
    reserved: int
    expected: int
    outcome: str
    at: datetime
    counted: bool = False  # already added into its wallet's checkpoint
    # The bounded diagnostic of its HTTP attempt (helius.Exchange), if one was made.
    transport: dict[str, Any] | None = None
    persisted: bool = False  # already in the run's audit table
    audit_id: UUID = field(default_factory=uuid4)  # its row, written IN_FLIGHT first


class BudgetedPort:
    """The only way an analysis reaches a provider: reserve, send, settle."""

    def __init__(
        self,
        port: ProviderPort,
        budget: SharedBudget,
        *,
        approval_id: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        reserved: Mapping[str, int] | None = None,
    ) -> None:
        self.port, self.budget, self.approval_id, self._clock = port, budget, approval_id, clock
        # What a call reserves: the approval's bound model, conservative by default.
        self.reserved: Mapping[str, int] = RESERVED if reserved is None else reserved
        self.calls: list[CallRecord] = []
        # Set by the analyzer for its run: the approval claim token, the audit
        # writer, and the check that says the run's window is closed.
        self.claim: str | None = None
        self.sink: Callable[[CallRecord], Awaitable[None]] | None = None
        self.closed: Callable[[], str | None] = lambda: None
        # Provider clock states over the answered attempts (VERIFIED, UNKNOWN, ...).
        self.provider_clock: dict[str, int] = {}

    def _exchange(self, record: CallRecord, *, refused: str | None = None) -> None:
        """Keep the transport's diagnostic of this attempt on its record (if any).

        An answer the transport let through but the client then refused (a
        wrong id, not JSON, a bad shape) is categorised by that refusal."""
        value = getattr(self.port, "last_exchange", None)
        if isinstance(value, Mapping):
            record.transport = dict(value)
            if refused is not None and record.transport.get("category") == "ANSWERED":
                record.transport["category"] = refused
            state = record.transport.get("provider_clock")
            if isinstance(state, str) and state != "NOT_CHECKED":
                self.provider_clock[state] = self.provider_clock.get(state, 0) + 1

    def _attempts(self) -> int | None:
        """HTTP attempts the port handed to its transport, if it counts them."""
        value = getattr(self.port, "attempts", None)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    async def _call(
        self, method: str, address: str | None, send: Callable[[], Awaitable[Any]]
    ) -> Any:
        if (reason := self.closed()) is not None:
            raise RunStop(reason)  # nothing reserved, nothing sent
        pace = getattr(self.port, "pace", None)
        if callable(pace) and (reason := await pace(self.closed)) is not None:
            # The window closed (or a stop came) while waiting for the pace.
            raise RunStop(reason)  # nothing reserved, nothing sent
        # After the wait: the ledger checks the approval, the request and the
        # credit limits again as it reserves.
        reservation = await self.budget.reserve(
            consumer=Consumer.WALLET_INTEL,
            approval_id=self.approval_id,
            method=method,
            reserved=self.reserved[method],
            expected=EXPECTED[method],
            wallet=address,
            claim=self.claim,
        )
        # From here on the reservation is always settled (sent or provably not),
        # except when the process itself dies: then it stays RESERVED, counted.
        before = self._attempts()
        # One record per reservation, kept in memory before anything can fail.
        record = CallRecord(
            address=address,
            method=method,
            reservation_id=reservation.id,
            reserved=self.reserved[method],
            expected=EXPECTED[method],
            outcome="IN_FLIGHT",
            at=self._clock(),
        )
        self.calls.append(record)
        try:
            if (reason := self.closed()) is not None:
                # The window closed while the ledger answered: never sent.
                raise RunStop(reason)
            # Audited before the attempt: a crash leaves the request IN_FLIGHT.
            await self._write(record)
            arm = getattr(self.port, "arm", None)
            if callable(arm):
                arm(method)  # exactly one HTTP attempt for this reservation
            answer = await send()
        except Exception as error:
            after = self._attempts()
            sent = before is None or after is None or after != before
            if not sent:
                outcome = f"NOT_SENT:{getattr(error, 'reason', None) or type(error).__name__}"
            else:
                outcome = str(getattr(error, "outcome", "PROVIDER_ERROR"))
                self._exchange(record, refused=outcome)  # kept also for a refused answer
            try:
                # Sent, or not provably unsent: its credits stay counted.
                await self.budget.settle(reservation.id, sent=sent, outcome=outcome)
            finally:
                record.outcome = outcome[:AUDIT_OUTCOME_CHARS]
                try:
                    await self._write(record)
                except RunStop as audit:
                    if isinstance(error, RunStop) and error.reason != audit.reason:
                        # Keep why the run stopped.
                        raise RunStop(
                            f"{audit.reason} after {error.reason}"[:STOP_REASON_CHARS]
                        ) from None
                    raise
            if isinstance(error, RunStop):
                raise
            if isinstance(error, UnsupportedTransactionVersion) and sent:
                raise UnsupportedTransactionVersion(UNSUPPORTED_TRANSACTION_VERSION) from None
            # The safe outcome code (e.g. RPC_-32602, SEND_STATUS_UNKNOWN), not only a type.
            raise ProviderUnavailable(f"{method} failed: {outcome}") from None
        finally:
            disarm = getattr(self.port, "disarm", None)
            if callable(disarm):
                disarm()
        self._exchange(record)
        try:
            await self.budget.settle(reservation.id, sent=True, outcome="OK")
        finally:
            record.outcome = "OK"
            await self._write(record)
        return answer

    async def _write(self, record: CallRecord) -> None:
        """Audit a request: written as it starts, its outcome written over it.
        An audit that cannot be written stops the run (it is not a provider
        error); the record stays in memory and the run's close writes it."""
        if self.sink is None:
            return
        try:
            await self.sink(record)
        except Exception:
            raise RunStop("AUDIT_UNAVAILABLE") from None
        record.persisted = True

    async def signatures(
        self,
        address: str,
        *,
        before: str | None,
        until: str | None,
        limit: int,
        wallet: str | None = None,
    ) -> object:
        """`wallet`: the wallet the listed account belongs to (a token account's
        owner), counted against the approval's wallet limit instead of it."""
        return await self._call(
            "getSignaturesForAddress",
            wallet or address,
            lambda: self.port.signatures(address, before=before, until=until, limit=limit),
        )

    async def transaction(
        self, signature: str, address: str, *, commitment: str, max_supported_version: int = 0
    ) -> Mapping[str, Any] | None:
        """One budgeted `getTransaction`. `max_supported_version` 1 only for a
        reader whose decoder verified version 1 (the enrichment); the port is
        asked with the keyword only then, so ports of version 0 stay as they are."""
        if max_supported_version:

            def send() -> Awaitable[Any]:
                return self.port.transaction(  # type: ignore[call-arg]
                    signature, commitment=commitment, max_supported_version=max_supported_version
                )

        else:

            def send() -> Awaitable[Any]:
                return self.port.transaction(signature, commitment=commitment)

        result: Mapping[str, Any] | None = await self._call("getTransaction", address, send)
        return result

    async def multiple_accounts(self, addresses: Sequence[str], address: str) -> Sequence[object]:
        result: Sequence[object] = await self._call(
            "getMultipleAccounts", address, lambda: self.port.multiple_accounts(addresses)
        )
        return result


@dataclass
class WalletResult:
    address: str
    hop: int
    coverage: str
    new_signatures: int = 0
    transactions_fetched: int = 0
    cache_hits: int = 0
    edges_added: int = 0
    pending: int = 0
    skipped_reason: str | None = None
    error: str | None = None
    signatures_seen: int = 0  # in its checkpoint after this pass
    budget_stopped: str | None = None
    interrupted: str | None = None  # the run stopped while this wallet was open
    undecodable: int = 0
    pages_read: int = 0
    requests: int = 0  # provider requests made for this wallet in this run
    read_now: bool = False  # this run read its history (or passed it cleanly)
    unsupported_version: int = 0  # transactions set aside: newer than version 0


@dataclass
class RunReport:
    run_id: UUID
    profile: str
    approval_id: str
    planned: list[str]
    results: list[WalletResult] = field(default_factory=list)
    not_reached: list[str] = field(default_factory=list)
    stop_reason: str | None = None
    cache_collisions: int = 0
    addresses_limit_hit: int = 0
    local_finish_seconds: float | None = None
    provider_clock: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        """Version 3 (RH-SOLANA-WALLET-GRAPH-RATE-LIMIT-FIX-01), per this run:

        - attempted: a request was made for the wallet (primaries and followed
          funders, so it can exceed `planned`);
        - analysed: its history was read **completely** by this run (an empty
          history read completely is a result: `analysed_empty_history`, a part
          of `analysed`);
        - partially_analysed: read in part by this run (gap, pending or set-aside
          transactions, or older history not reached); disjoint from analysed;
        - stopped: its pass was interrupted by the run's stop or the budget;
        - failed: its pass ended on a provider error;
        - not_reached: planned primaries the run never came to.

        A wallet whose pass stopped before reading anything is an attempt, not
        an analysis. `primaries` and `funders` split the counts by hop.
        Version 2 counted partial histories inside `analysed` (with
        `analysed_complete` apart); version 1 counted every reached wallet."""
        coverage: dict[str, int] = {}
        for item in self.results:
            coverage[item.coverage] = coverage.get(item.coverage, 0) + 1
        reached = [item for item in self.results if not item.skipped_reason]

        def counts(items: list[WalletResult]) -> dict[str, int]:
            # Analysed by this run: coverage from an earlier run does not count
            # for a wallet this run did not read.
            read = [item for item in items if item.read_now]
            complete = [item for item in read if item.coverage == Coverage.HISTORY_COMPLETE.value]
            return {
                "attempted": sum(1 for item in items if item.requests > 0),
                "analysed": len(complete),
                "analysed_empty_history": sum(1 for item in complete if item.signatures_seen == 0),
                "partially_analysed": sum(1 for item in read if item.coverage in PARTIAL_COVERAGE),
                "stopped": sum(1 for item in items if item.interrupted or item.budget_stopped),
                "failed": sum(1 for item in items if item.error),
            }

        totals = counts(reached)
        primaries = counts([item for item in reached if item.hop == 0])
        funders = counts([item for item in reached if item.hop > 0])
        return {
            "summary_version": 3,
            "planned": len(self.planned),
            **totals,
            "reached": len(reached),
            "skipped": len(self.results) - len(reached),
            "not_reached": len(self.not_reached),
            "primaries": {"planned": len(self.planned), **primaries},
            "funders": funders,
            "coverage": dict(sorted(coverage.items())),
            "transactions_fetched": sum(item.transactions_fetched for item in self.results),
            "transactions_unsupported_version": sum(
                item.unsupported_version for item in self.results
            ),
            "cache_hits": sum(item.cache_hits for item in self.results),
            "edges_added": sum(item.edges_added for item in self.results),
            "distinct_addresses": len({item.address for item in self.results}),
            "addresses_limit_hit": self.addresses_limit_hit,
            "cache_collisions": self.cache_collisions,
            "stop_reason": self.stop_reason,
            "provider_clock": dict(sorted(self.provider_clock.items())),
        }


_Stop = RunStop


class WalletAnalyzer:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        port: BudgetedPort,
        *,
        profile: AnalysisProfile,
        source: SourceSpec,
        ledger_id: UUID | None,
        finality: Finality = Finality.FINALIZED,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        duration_seconds: int | None = None,
        stop_requested: Callable[[], bool | str | None] | None = None,
    ) -> None:
        if not profile.enabled:
            raise ValueError(f"Profile {profile.name} is not enabled")
        if finality.value not in STRONG:
            raise ValueError("Funding evidence needs confirmed or finalized transactions")
        self.sessions, self.port, self.profile, self.source = sessions, port, profile, source
        self.ledger_id, self.finality = ledger_id, finality
        self._clock, self._monotonic = clock, monotonic
        limit = min(profile.max_duration_seconds, duration_seconds or profile.max_duration_seconds)
        self._duration = limit
        self._deadline = 0.0
        self._stop_requested = stop_requested or (lambda: False)
        self._claimed = False
        self._report: RunReport | None = None

    def _now(self) -> datetime:
        return self._clock()

    def _closed(self) -> str | None:
        """Why no further request may be sent, if so (checked by the port too)."""
        stop = self._stop_requested()
        if stop:
            # A reason the caller names (e.g. EXCLUSIVITY_LOST), or a plain stop.
            return stop_code(stop, "STOP_REQUESTED")
        if self._monotonic() >= self._deadline:
            return "TIME_LIMIT"
        return None

    def _check_time(self) -> None:
        if (reason := self._closed()) is not None:
            raise _Stop(reason)

    async def _audit(self, call: CallRecord) -> None:
        """Each request into the run's audit as it happens (crash-safe)."""
        report = self._report
        if report is None:
            return
        async with self.sessions.begin() as session:
            await self._upsert_call(session, report.run_id, call)

    async def _upsert_call(self, session: AsyncSession, run_id: UUID, call: CallRecord) -> None:
        """One audit row per request (its id): inserted once, its outcome written
        over it, whether or not an earlier write was acknowledged."""
        outcome = call.outcome[:AUDIT_OUTCOME_CHARS]
        await session.execute(
            _insert(session, provider_calls)
            .values(
                id=call.audit_id,
                run_id=run_id,
                address=call.address,
                method=call.method,
                reservation_id=call.reservation_id,
                reserved=call.reserved,
                expected=call.expected,
                outcome=outcome,
                at=call.at,
                is_fixture=self.source.is_fixture,
            )
            .on_conflict_do_update(index_elements=["id"], set_={"outcome": outcome})
        )
        if call.transport is not None:
            values = _diagnostic_row(call.transport)
            await session.execute(
                _insert(session, transport_diagnostics)
                .values(
                    call_id=call.audit_id,
                    run_id=run_id,
                    at=call.at,
                    is_fixture=self.source.is_fixture,
                    **values,
                )
                .on_conflict_do_update(index_elements=["call_id"], set_=values)
            )

    async def _assert_real_memory(self) -> None:
        """A real run needs a memory without any synthetic analysis data."""
        tables = (analysis_checkpoints, edges, tx_cache, wallet_signatures, analysis_runs)
        async with self.sessions() as session:
            for table in tables:
                found = (
                    await session.execute(
                        select(func.count()).select_from(table).where(table.c.is_fixture.is_(True))
                    )
                ).scalar_one()
                if found:
                    raise AnalysisRefused("FIXTURE_DATA_IN_REAL_MEMORY")

    async def _start_window(self) -> None:
        """Claim the approval and fix the deadline (monotonic, never past its end)."""
        budget, approval_id = self.port.budget, self.port.approval_id
        report = self._report
        assert report is not None
        token = f"wallet-analysis:{report.run_id}"
        await budget.claim(approval_id, run_token=token, actor=token)
        self._claimed = True
        self.port.claim = token
        info = await budget.approval(approval_id)
        end = None if info is None else info.get("effective_end")
        if info is None or info["state"] != "ACTIVE" or end is None:
            raise BudgetRefused("APPROVAL_NOT_ACTIVE")
        left = (end - self._now()).total_seconds()
        if left <= 0:
            raise BudgetRefused("APPROVAL_EXPIRED")
        self._deadline = self._monotonic() + min(float(self._duration), left)

    # -- run -----------------------------------------------------------------

    async def run(self, addresses: Sequence[str], *, queue_batch: UUID | None = None) -> RunReport:
        wanted = list(dict.fromkeys(canonical(item) for item in addresses))
        planned = wanted[: self.profile.max_primary_wallets]
        report = RunReport(
            run_id=uuid4(),
            profile=self.profile.name,
            approval_id=self.port.approval_id,
            planned=planned,
            not_reached=wanted[self.profile.max_primary_wallets :],
        )
        if not self.source.is_fixture:
            await self._assert_real_memory()
        now = self._now()
        try:
            await self._open_run(report, now)
        except IntegrityError:  # a concurrent run took the approval first
            raise BudgetRefused("APPROVAL_ALREADY_USED_IN_THIS_MEMORY") from None
        self._report = report
        self.port.sink = self._audit
        self.port.closed = self._closed
        # Nothing is sent before the window is set: until then it is closed.
        self._deadline = float("-inf")
        cap = self.profile.max_total_addresses
        try:
            try:
                await self._start_window()
            except BudgetRefused as refused:
                report.stop_reason = f"BUDGET:{refused.code}"
                report.not_reached.extend(planned)
                planned = []
            for index, address in enumerate(planned):
                if report.stop_reason is not None:
                    report.not_reached.extend(planned[index:])
                    break
                if cap is not None and len({item.address for item in report.results}) >= cap:
                    report.addresses_limit_hit += 1
                    report.not_reached.extend(planned[index:])
                    report.stop_reason = "ADDRESS_LIMIT"
                    break
                result = await self._wallet(address, hop=0, report=report)
                report.results.append(result)
                if (
                    report.stop_reason is None
                    and self.profile.max_hops >= 1
                    and not result.skipped_reason
                ):
                    for funder in await self._funders(address, report):
                        if report.stop_reason is not None:
                            break
                        seen = {item.address for item in report.results}
                        if cap is not None and funder not in seen and len(seen) >= cap:
                            report.addresses_limit_hit += 1  # the funder is left for later
                            continue
                        report.results.append(await self._wallet(funder, hop=1, report=report))
        except Exception as error:
            # Unexpected: the run is recorded as FAILED with every call it made,
            # then the error is raised (fail closed, never silently continued).
            done = {item.address for item in report.results}
            report.not_reached.extend(item for item in planned if item not in done)
            report.stop_reason = f"ERROR:{type(error).__name__}"
            await self._finish_bounded(report, queue_batch, failed=True)
            raise
        await self._finish_bounded(report, queue_batch)
        return report

    async def _finish_bounded(
        self, report: RunReport, queue_batch: UUID | None, *, failed: bool = False
    ) -> None:
        """The local closing work, bounded apart from the provider window and measured."""
        started = self._monotonic()
        try:
            async with asyncio.timeout(LOCAL_FINISH_LIMIT_SECONDS):
                await self._finish(report, queue_batch, failed=failed)
        finally:
            report.local_finish_seconds = round(self._monotonic() - started, 3)
            # One approval, one run: consumed here, outside the local time bound
            # and whatever the closing work did, so no run or memory can spend
            # its remainder. An approval the ledger already ended stays as it
            # is; one this run never claimed is not this run's to consume.
            if self._claimed:
                try:
                    await self.port.budget.finish(
                        self.port.approval_id, actor=f"wallet-analysis:{report.run_id}"
                    )
                except BudgetRefused:
                    pass
                except Exception:
                    if not failed:
                        raise
                    # A failed run raises its own error; `close-run` consumes
                    # the approval later (it stays claimed, so unusable).

    async def _open_run(self, report: RunReport, now: datetime) -> None:
        async with self.sessions.begin() as session:
            used = (
                await session.execute(
                    select(func.count())
                    .select_from(analysis_runs)
                    .where(analysis_runs.c.approval_id == self.port.approval_id)
                )
            ).scalar_one()
            if used:  # a second, local guard: one approval, one run, in this memory
                raise BudgetRefused("APPROVAL_ALREADY_USED_IN_THIS_MEMORY")
            await ensure_source(session, self.source, now)
            await session.execute(
                analysis_runs.insert().values(
                    run_id=report.run_id,
                    profile=self.profile.name,
                    approval_id=self.port.approval_id,
                    ledger_id=self.ledger_id,
                    started_at=now,
                    status="RUNNING",
                    summary={},
                    is_fixture=self.source.is_fixture,
                )
            )

    async def _finish(
        self, report: RunReport, queue_batch: UUID | None, *, failed: bool = False
    ) -> None:
        now = self._now()
        report.provider_clock = dict(self.port.provider_clock)
        async with self.sessions.begin() as session:
            for call in self.port.calls:
                # Every request once, with its last outcome (written or not before).
                await self._upsert_call(session, report.run_id, call)
            self.port.calls.clear()
            await session.execute(
                update(analysis_runs)
                .where(
                    analysis_runs.c.run_id == report.run_id,
                    analysis_runs.c.status == "RUNNING",  # never over a close-run
                )
                .values(
                    finished_at=now,
                    status="FAILED" if failed else "STOPPED" if report.stop_reason else "FINISHED",
                    stop_reason=report.stop_reason and report.stop_reason[:STOP_REASON_CHARS],
                    summary=report.summary(),
                )
            )
            if queue_batch is not None:
                for item in report.results:
                    if item.hop != 0:
                        continue
                    state, note = _queue_outcome(item)
                    await _queue_state(session, queue_batch, item.address, state, note, now)
                for address in report.not_reached:
                    note = f"NOT_REACHED: {report.stop_reason or 'PROFILE_LIMIT'}"
                    await _queue_state(session, queue_batch, address, "QUEUED", note, now)

    # -- one wallet ----------------------------------------------------------

    async def _wallet(self, address: str, *, hop: int, report: RunReport) -> WalletResult:
        pages = (
            self.profile.max_signature_pages
            if hop == 0
            else self.profile.max_funder_signature_pages
        )
        tx_limit = (
            self.profile.max_transactions_per_wallet
            if hop == 0
            else self.profile.max_funder_transactions
        )
        result = WalletResult(address=address, hop=hop, coverage=Coverage.ANALYSIS_PENDING.value)
        async with self.sessions() as session:
            kind = await account_kind(session, address)
            checkpoint = await _checkpoint(session, address)
            registered = (
                await session.execute(
                    select(wallets.c.is_fixture).where(
                        wallets.c.chain == CHAIN, wallets.c.address == address
                    )
                )
            ).scalar_one_or_none()
        if kind is not AddressKind.SIGNING_KEY:
            result.skipped_reason = f"NOT_A_SIGNING_KEY:{kind.value}"
            return result
        mine = self.source.is_fixture
        if (registered is not None and bool(registered) != mine) or (
            checkpoint is not None and bool(checkpoint["is_fixture"]) != mine
        ):
            # A synthetic run never writes into a real wallet's analysis, nor
            # a real run into a synthetic one.
            result.skipped_reason = "FIXTURE_REAL_MISMATCH"
            return result
        if (
            checkpoint is not None
            and checkpoint["error"]
            and checkpoint["attempts"] >= self.profile.max_attempts_per_wallet
        ):
            result.skipped_reason = "ATTEMPTS_USED"
            result.coverage = checkpoint["coverage"]  # what was read stays what it was
            return result
        state = checkpoint or _fresh(
            address, self.profile.name, hop, self._now(), self.source.is_fixture
        )
        state["profile"], state["error"] = self.profile.name, None
        try:
            await self._history(address, state, pages, result)
            await self._transactions(address, state, tx_limit, result)
        except BudgetRefused as refused:
            result.budget_stopped = refused.code
            report.stop_reason = f"BUDGET:{refused.code}"
        except _Stop as stop:
            result.interrupted = stop.reason
            report.stop_reason = stop.reason
        except (ProviderUnavailable, HistoryError) as error:
            result.error = str(error)[:120]
            state["error"] = result.error
            state["attempts"] += 1  # consecutive failures
        else:
            state["attempts"] = 0  # a clean pass: earlier failures no longer count
        await self._save(address, state, result)
        return result

    async def _history(
        self, address: str, state: dict[str, Any], pages: int, result: WalletResult
    ) -> None:
        limit = self.profile.page_size
        used = 0
        # Toward the start first: where a wallet's funding came from is what a
        # page budget is for. Newer signatures are checked once the start is
        # reached, or when the profile allows more than one page.
        # With a single page, known gaps are filled before the next newer
        # check (which could open another gap), so they cannot starve.
        check_newer = (state["reached_start"] and (pages > 1 or not state["gaps"])) or (
            state["newest_signature"] is not None and pages > 1
        )
        if check_newer and used < pages:
            self._check_time()
            known = state["newest_signature"]  # None: an empty history, asked again
            page = parse_page(
                await self.port.signatures(address, before=None, until=known, limit=limit),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if page:
                if known is None:
                    # The history was empty and now is not: read like a first page.
                    state["oldest_signature"], state["oldest_slot"] = (
                        page[-1].signature,
                        page[-1].slot,
                    )
                    state["reached_start"] = len(page) < limit
                elif len(page) == limit:  # more newer ones than one page: a known gap
                    _add_gap(state, {"before": page[-1].signature, "until": known})
                state["newest_signature"], state["newest_slot"] = page[0].signature, page[0].slot
            _window(state, "newer", None, page)
            result.pages_read += 1
        while used < pages and not state["reached_start"]:
            self._check_time()
            page = parse_page(
                await self.port.signatures(
                    address, before=state["oldest_signature"], until=None, limit=limit
                ),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if page:
                if state["newest_signature"] is None:
                    state["newest_signature"], state["newest_slot"] = (
                        page[0].signature,
                        page[0].slot,
                    )
                state["oldest_signature"], state["oldest_slot"] = page[-1].signature, page[-1].slot
            if len(page) < limit:
                state["reached_start"] = True
            _window(state, "older", state["oldest_signature"], page)
            result.pages_read += 1
        while used < pages and state["gaps"]:
            self._check_time()
            gap = state["gaps"][0]
            page = parse_page(
                await self.port.signatures(
                    address, before=gap["before"], until=gap["until"], limit=limit
                ),
                limit=limit,
            )
            used += 1
            result.new_signatures += await self._store_page(address, page, state)
            if len(page) < limit:
                state["gaps"].pop(0)
            else:
                gap["before"] = page[-1].signature
            _window(state, "gap", gap["before"], page)
            result.pages_read += 1

    async def _store_page(
        self, address: str, page: Sequence[SignatureInfo], state: dict[str, Any]
    ) -> int:
        now = self._now()
        added = 0
        async with self.sessions.begin() as session:
            for item in page:
                added += await insert_ignore(
                    session,
                    wallet_signatures,
                    {
                        "chain": CHAIN,
                        "address": address,
                        "signature": item.signature,
                        "slot": item.slot,
                        "block_time": item.block_time,
                        "failed": item.failed,
                        "confirmation": item.confirmation,
                        "seen_at": now,
                        # A failed transaction moved nothing: nothing to fetch for it.
                        "processed_at": now if item.failed else None,
                        "is_fixture": self.source.is_fixture,
                    },
                    ["chain", "address", "signature"],
                )
        state["signatures_seen"] += added
        return added

    async def _transactions(
        self, address: str, state: dict[str, Any], limit: int, result: WalletResult
    ) -> None:
        async with self.sessions() as session:
            open_rows = (
                await session.execute(
                    select(wallet_signatures).where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == address,
                        wallet_signatures.c.processed_at.is_(None),
                        wallet_signatures.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).all()
        listed = [
            SignatureInfo(
                row.signature, int(row.slot), row.block_time, row.failed, row.confirmation
            )
            for row in open_rows
        ]
        slots = {item.signature: item.slot for item in listed}
        for signature in choose_transactions(listed, limit):
            cached = await self._cached(signature)
            if cached is not None:
                decoded, raw_sha = cached
                result.cache_hits += 1
                state["cache_hits"] += 1
            else:
                self._check_time()
                try:
                    raw = await self.port.transaction(
                        signature, address, commitment=self.finality.value.lower()
                    )
                except UnsupportedTransactionVersion:
                    # One transaction the reader cannot read: set aside (never
                    # asked again), counted as a gap; the wallet goes on, its
                    # history stays partial and no edge rests on it.
                    await self._undecodable(address, signature, UNSUPPORTED_TRANSACTION_VERSION)
                    result.undecodable += 1
                    result.unsupported_version += 1
                    continue
                result.transactions_fetched += 1
                state["transactions_fetched"] += 1
                if raw is None:
                    continue  # not found at this commitment: stays pending
                try:
                    decoded, raw_sha = await self._remember(raw, signature, slots[signature])
                except DecodeError as error:
                    # This one transaction is set aside (never fetched again);
                    # the wallet's analysis goes on and its history stays PARTIAL.
                    await self._undecodable(address, signature, str(error))
                    result.undecodable += 1
                    continue
            result.edges_added += await self._apply(address, decoded, raw_sha)

    async def _cached(self, signature: str) -> tuple[DecodedTransaction, str] | None:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(tx_cache.c.finality, tx_cache.c.decoded, tx_cache.c.raw_sha256).where(
                        tx_cache.c.chain == CHAIN,
                        tx_cache.c.signature == signature,
                        tx_cache.c.decoder_version == DECODER_VERSION,
                        tx_cache.c.finality.in_(sorted(STRONG)),
                        tx_cache.c.is_fixture.is_(self.source.is_fixture),
                    )
                )
            ).all()
        if not rows:
            return None
        best = max(rows, key=lambda row: row.finality == "FINALIZED")
        return DecodedTransaction.from_document(best.decoded), str(best.raw_sha256)

    async def _remember(
        self, raw: Mapping[str, Any], asked: str, listed_slot: int | None = None
    ) -> tuple[DecodedTransaction, str]:
        now = self._now()
        decoded = decode(
            raw, finality=self.finality.value, received_at=now, is_fixture=self.source.is_fixture
        )
        if decoded.signature != asked:
            # A provider fault, not this transaction's: it stays open and the
            # wallet counts an attempt (no answer for another signature is kept).
            raise ProviderUnavailable("getTransaction answered for another signature")
        if listed_slot is not None and decoded.slot != listed_slot:
            # The provider contradicts its own listing: neither answer is evidence.
            raise ProviderUnavailable("getTransaction slot contradicts the signature listing")
        raw_sha = digest(canonical_json(raw))
        async with self.sessions.begin() as session:
            stored = await insert_ignore(
                session,
                tx_cache,
                {
                    "chain": CHAIN,
                    "signature": decoded.signature,
                    "finality": decoded.finality,
                    "decoder_version": DECODER_VERSION,
                    "slot": decoded.slot,
                    "block_time": decoded.block_time,
                    "success": decoded.success,
                    "raw_sha256": raw_sha,
                    "decoded": decoded.document(),
                    "fetched_at": now,
                    "source_key": self.source.source_key,
                    "is_fixture": self.source.is_fixture,
                },
                ["chain", "signature", "finality", "decoder_version"],
            )
            if not stored:
                other = (
                    await session.execute(
                        select(tx_cache.c.is_fixture).where(
                            tx_cache.c.chain == CHAIN,
                            tx_cache.c.signature == decoded.signature,
                            tx_cache.c.finality == decoded.finality,
                            tx_cache.c.decoder_version == DECODER_VERSION,
                        )
                    )
                ).scalar_one_or_none()
                if other is not None and bool(other) != self.source.is_fixture:
                    # The other kind holds this key: this answer is used as
                    # fetched (never the other's), but not cached — and counted.
                    if self._report is not None:
                        self._report.cache_collisions += 1
        return decoded, raw_sha

    async def _undecodable(self, address: str, signature: str, reason: str) -> None:
        now = self._now()
        async with self.sessions.begin() as session:
            await session.execute(
                update(wallet_signatures)
                .where(
                    wallet_signatures.c.chain == CHAIN,
                    wallet_signatures.c.address == address,
                    wallet_signatures.c.signature == signature,
                )
                .values(processed_at=now, decode_error=reason[:120])
            )

    async def _apply(self, address: str, decoded: DecodedTransaction, raw_sha: str) -> int:
        """Evidence and edges for one decoded transaction; marks it processed for `address`.

        The transaction is stored as one or more bounded evidence parts; every
        edge rests on the part that holds its own movement (signature,
        instruction position, accounts, amount), with the provider answer's
        digest as a reproducible reference. A movement beyond the part limit
        makes no edge."""
        now = self._now()
        found, skipped = wallet_edges(decoded)
        parts = _evidence_parts(decoded, skipped, raw_sha)
        added = 0
        async with self.sessions.begin() as session:
            part_ids: list[UUID] = []
            for content in parts:
                evidence_id, _ = await add_evidence(
                    session,
                    EvidenceSpec(
                        evidence_type=EvidenceType.ONCHAIN_TRANSACTION,
                        source_key=self.source.source_key,
                        subject_kind="TRANSACTION",
                        subject=decoded.signature,
                        known_at=now,
                        observed_at=decoded.block_time,
                        observed_at_basis="BLOCK_TIME",
                        slot=decoded.slot,
                        signature=decoded.signature,
                        finality=Finality(decoded.finality),
                        provider=None if self.source.is_fixture else "HELIUS_FREE",
                        content=content,
                        is_fixture=self.source.is_fixture,
                    ),
                    now,
                )
                part_ids.append(evidence_id)
            located = _movement_parts(parts)
            for edge in found:
                position = (edge.outer_index, edge.inner_index)
                if edge.relation == Relation.FEE_PAYER.value or position == (None, None):
                    part = 0  # the fee payer is stated by every part
                elif position in located:
                    part = located[position]
                else:
                    continue  # its movement is in no stored part: no edge without proof
                _, created = await add_edge(
                    session,
                    EdgeSpec(
                        source_address=edge.source,
                        target_address=edge.target,
                        relation=Relation(edge.relation),
                        evidence_id=part_ids[part],
                        source_key=self.source.source_key,
                        known_at=now,
                        asset=edge.asset,
                        amount_raw=edge.amount_raw,
                        signature=decoded.signature,
                        instruction_index=edge.outer_index,
                        inner_instruction_index=edge.inner_index,
                        slot=decoded.slot,
                        occurred_at=decoded.block_time,
                        is_fixture=self.source.is_fixture,
                    ),
                )
                added += int(created)
            await session.execute(
                update(wallet_signatures)
                .where(
                    wallet_signatures.c.chain == CHAIN,
                    wallet_signatures.c.address == address,
                    wallet_signatures.c.signature == decoded.signature,
                )
                .values(processed_at=now)
            )
        return added

    async def _save(self, address: str, state: dict[str, Any], result: WalletResult) -> None:
        now = self._now()
        async with self.sessions.begin() as session:
            pending = (
                await session.execute(
                    select(func.count())
                    .select_from(wallet_signatures)
                    .where(
                        wallet_signatures.c.chain == CHAIN,
                        wallet_signatures.c.address == address,
                        or_(
                            wallet_signatures.c.processed_at.is_(None),
                            wallet_signatures.c.decode_error.is_not(None),
                        ),
                    )
                )
            ).scalar_one()
            spent = [
                call for call in self.port.calls if call.address == address and not call.counted
            ]
            read = result.pages_read or result.transactions_fetched or result.cache_hits
            stopped = result.interrupted is not None or result.budget_stopped is not None
            result.requests = len(spent)
            result.read_now = bool(read or (not state["error"] and not stopped))
            if result.read_now:
                # A pass that read nothing keeps the read time: a request that
                # was stopped or refused is an attempt, not an analysis. (A first
                # checkpoint carries its creation time, the column being NOT
                # NULL: its coverage, not this time, says whether it was read.)
                state["analysed_at"] = now
            state.update(
                updated_at=now,
                pending_transactions=int(pending),
                requests=state["requests"] + len(spent),
                credits_reserved=state["credits_reserved"] + sum(call.reserved for call in spent),
                credits_expected=state["credits_expected"] + sum(call.expected for call in spent),
                stop_reason=_stop_note(result),
            )
            state["coverage"] = coverage_of(
                pages_read=len(state["windows"]),
                reached_start=state["reached_start"],
                gaps=state["gaps"],
                pending=int(pending),
                error=state["error"],
                budget_stopped=result.budget_stopped is not None,
            ).value
            if (
                state["error"]
                and state["attempts"] >= self.profile.max_attempts_per_wallet
                and not state["windows"]
            ):
                # Never read at all. A history read before keeps its coverage:
                # a later failure does not undo what was read.
                state["coverage"] = Coverage.HISTORY_UNAVAILABLE.value
            for call in spent:
                call.counted = True
            await session.execute(
                analysis_checkpoints.delete().where(
                    analysis_checkpoints.c.chain == CHAIN, analysis_checkpoints.c.address == address
                )
            )
            await session.execute(analysis_checkpoints.insert().values(**state))
        result.coverage, result.pending = state["coverage"], int(pending)
        result.signatures_seen = int(state["signatures_seen"])

    # -- one hop ---------------------------------------------------------------

    async def _funders(self, address: str, report: RunReport) -> list[str]:
        """At most `max_funders_followed` funders of `address`, one hop, earliest
        first. A funder already analysed takes its place without being asked
        again (a later sender never moves up in its stead); services and
        potential hubs are passed over."""
        mine = self.source.is_fixture
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(edges.c.source_address)
                    .where(
                        edges.c.chain == CHAIN,
                        edges.c.target_address == address,
                        edges.c.relation.in_(
                            [Relation.FUNDING_PROVEN.value, Relation.SOL_TRANSFER.value]
                        ),
                        edges.c.is_fixture.is_(mine),
                    )
                    .order_by(edges.c.occurred_at, edges.c.slot, edges.c.id)
                    .limit(50)
                )
            ).scalars()
            candidates = list(dict.fromkeys(rows))
            services = await service_addresses(session, candidates, include_fixture=mine)
            analysed = set(
                (
                    await session.execute(
                        select(analysis_checkpoints.c.address).where(
                            analysis_checkpoints.c.chain == CHAIN,
                            analysis_checkpoints.c.address.in_(candidates or [""]),
                        )
                    )
                ).scalars()
            )
            chosen: list[str] = []
            places = 0
            for candidate in candidates:
                if places >= self.profile.max_funders_followed:
                    break
                if candidate == address or candidate in services:
                    continue
                fan_out = (
                    await session.execute(
                        select(func.count()).select_from(
                            select(edges.c.id)
                            .where(
                                edges.c.chain == CHAIN,
                                edges.c.source_address == candidate,
                                edges.c.relation.in_(VALUE_RELATIONS),
                                edges.c.is_fixture.is_(mine),
                            )
                            .limit(HUB_FAN_OUT + 1)
                            .subquery()
                        )
                    )
                ).scalar_one()
                if fan_out > HUB_FAN_OUT:
                    continue  # a potential hub is never followed
                places += 1
                if candidate not in analysed:
                    chosen.append(candidate)
        if not chosen:
            return []
        try:
            self._check_time()
            accounts = await self.port.multiple_accounts(chosen, address)
        except BudgetRefused as refused:
            report.stop_reason = f"BUDGET:{refused.code}"
            return []
        except _Stop as stop:
            report.stop_reason = stop.reason
            return []
        except ProviderUnavailable:
            return []
        finally:
            await self._book(address)
        return [
            item
            for item, account in zip(chosen, accounts, strict=False)
            if isinstance(account, Mapping)
            and account.get("owner") == SYSTEM_PROGRAM
            and account.get("executable") is False
        ]

    async def _book(self, address: str) -> None:
        """Add calls made for `address` after its checkpoint was saved (the
        account check of its funders) to that checkpoint."""
        spent = [call for call in self.port.calls if call.address == address and not call.counted]
        if not spent:
            return
        async with self.sessions.begin() as session:
            await session.execute(
                update(analysis_checkpoints)
                .where(
                    analysis_checkpoints.c.chain == CHAIN,
                    analysis_checkpoints.c.address == address,
                )
                .values(
                    requests=analysis_checkpoints.c.requests + len(spent),
                    credits_reserved=analysis_checkpoints.c.credits_reserved
                    + sum(call.reserved for call in spent),
                    credits_expected=analysis_checkpoints.c.credits_expected
                    + sum(call.expected for call in spent),
                    updated_at=self._now(),
                )
            )
        for call in spent:
            call.counted = True


def _fresh(address: str, profile: str, hop: int, now: datetime, is_fixture: bool) -> dict[str, Any]:
    return {
        "chain": CHAIN,
        "address": address,
        "profile": profile,
        "hop": hop,
        "analysed_at": now,
        "newest_signature": None,
        "newest_slot": None,
        "oldest_signature": None,
        "oldest_slot": None,
        "reached_start": False,
        "gaps": [],
        "windows": [],
        "signatures_seen": 0,
        "pending_transactions": 0,
        "transactions_fetched": 0,
        "cache_hits": 0,
        "coverage": Coverage.ANALYSIS_PENDING.value,
        "stop_reason": None,
        "error": None,
        "attempts": 0,
        "requests": 0,
        "credits_reserved": 0,
        "credits_expected": 0,
        "is_fixture": is_fixture,
        "updated_at": now,
    }


async def _checkpoint(session: AsyncSession, address: str) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(analysis_checkpoints).where(
                analysis_checkpoints.c.chain == CHAIN, analysis_checkpoints.c.address == address
            )
        )
    ).one_or_none()
    if row is None:
        return None
    state = dict(row._mapping)
    state["gaps"] = [dict(item) for item in state["gaps"] or []]
    state["windows"] = list(state["windows"] or [])
    return state


def _add_gap(state: dict[str, Any], gap: dict[str, Any]) -> None:
    """Record a known gap; beyond MAX_GAPS the two newest merge into one wider
    gap (re-reading what lies between is harmless: storing is idempotent)."""
    state["gaps"].append(gap)
    if len(state["gaps"]) > MAX_GAPS:
        older, newer = state["gaps"][-2], state["gaps"][-1]
        state["gaps"][-2:] = [{"before": newer["before"], "until": older["until"]}]


def _window(
    state: dict[str, Any], kind: str, cursor: str | None, page: Sequence[SignatureInfo]
) -> None:
    state["windows"] = [
        *state["windows"],
        {
            "kind": kind,
            "cursor": cursor,
            "count": len(page),
            "newest_slot": page[0].slot if page else None,
            "oldest_slot": page[-1].slot if page else None,
        },
    ][-MAX_WINDOWS:]


def _evidence_content(decoded: DecodedTransaction, skipped: Sequence[str]) -> dict[str, Any]:
    """The first evidence part (kept for callers that want one row)."""
    return _evidence_parts(decoded, skipped, "")[0]


def _evidence_parts(
    decoded: DecodedTransaction, skipped: Sequence[str], raw_sha: str
) -> list[dict[str, Any]]:
    """The transaction as bounded evidence parts: each part holds as many
    whole movements as fit the size bound, so every movement that becomes an
    edge is stated in full in the part the edge rests on. At most
    `MAX_EVIDENCE_PARTS` parts; movements beyond are counted, not stored."""
    parts: list[dict[str, Any]] = []
    start = 0
    total = len(decoded.transfers)
    while True:
        kept = min(EVIDENCE_TRANSFERS, total - start)
        while True:
            content = _content(decoded, skipped, start, kept, len(parts), raw_sha)
            # Measured with the totals filled in at their widest (set below).
            content["parts_total"] = MAX_EVIDENCE_PARTS
            content["transfers_stored"] = total
            if len(canonical_json(content).encode()) <= EVIDENCE_BYTES:
                break
            if kept == 0:
                break  # nothing but the fixed fields: bounded by the store's 4 KB check
            kept = kept // 2
        parts.append(content)
        start += kept
        if start >= total or kept == 0 or len(parts) >= MAX_EVIDENCE_PARTS:
            break
    for content in parts:
        content["parts_total"] = len(parts)
        content["transfers_stored"] = start
    return parts


def _movement_parts(parts: Sequence[Mapping[str, Any]]) -> dict[tuple[Any, Any], int]:
    """Which part states the movement at each instruction position."""
    located: dict[tuple[Any, Any], int] = {}
    for index, content in enumerate(parts):
        for item in content["transfers"]:
            outer, inner = item["position"]
            located.setdefault((outer, inner), index)
    return located


def _content(
    decoded: DecodedTransaction,
    skipped: Sequence[str],
    start: int,
    kept: int,
    part: int,
    raw_sha: str,
) -> dict[str, Any]:
    return {
        "signature": decoded.signature,
        "success": decoded.success,
        "version": decoded.version,
        "fee_payer": decoded.fee_payer,
        "signers": list(decoded.signers[:8]),
        "transfers": [
            {
                "movement": item.movement.value,
                "source": item.source,
                "target": item.target,
                "amount_raw": str(item.amount_raw),
                "asset": item.asset,
                "position": [item.outer_index, item.inner_index],
            }
            for item in decoded.transfers[start : start + kept]
        ],
        "transfers_total": len(decoded.transfers),
        "transfers_kept": kept,
        "part": part,
        "first_transfer": start,
        # A reproducible reference: the provider answer's digest and the decoder.
        "provider_answer_sha256": raw_sha,
        "unsupported": list(decoded.unsupported)[:10] if part == 0 else [],
        "left_out": sorted(set(skipped))[:10] if part == 0 else [],
        "lookup_table_addresses": decoded.lookup_table_addresses,
        "decoder_version": decoded.decoder_version,
    }


def _stop_note(result: WalletResult) -> str | None:
    """Why this wallet's pass stopped (budget or run stop), for its checkpoint."""
    reason = result.budget_stopped or result.interrupted
    return None if not reason else reason[:STOP_REASON_CHARS]


_INT32: Final = 2**31 - 1


def _bounded(value: Any, *, limit: int = _INT32) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(max(-limit, min(limit, value)))


def _text(value: Any, size: int, default: str) -> str:
    return value[:size] if isinstance(value, str) and value.isprintable() and value else default


def _diagnostic_row(exchange: Mapping[str, Any]) -> dict[str, Any]:
    """A transport diagnostic as stored: every field bounded, nothing but safe facts."""
    names = exchange.get("header_names")
    kept = [
        item
        for item in (names if isinstance(names, list) else [])[:32]
        if isinstance(item, str) and 0 < len(item) <= 40
    ]
    skew = exchange.get("clock_skew_seconds")
    return {
        "method": _text(exchange.get("method"), 40, "UNKNOWN"),
        "request_id": _bounded(exchange.get("request_id"), limit=2**62),
        "http_status": _bounded(exchange.get("http_status"), limit=999),
        "response_bytes": _bounded(exchange.get("response_bytes"), limit=2**62),
        "elapsed_ms": _bounded(exchange.get("elapsed_ms")),
        "date_headers": _bounded(exchange.get("date_headers"), limit=10_000) or 0,
        "date_status": _text(exchange.get("date_status"), 20, "NOT_CHECKED"),
        "provider_clock": _text(exchange.get("provider_clock"), 20, "NOT_CHECKED"),
        "clock_skew_ms": (
            _bounded(skew * 1000)
            if isinstance(skew, int | float) and not isinstance(skew, bool)
            else None
        ),
        "category": _text(exchange.get("category"), 40, "UNKNOWN"),
        "header_names": kept,
        "header_names_dropped": _bounded(exchange.get("header_names_dropped"), limit=10_000) or 0,
        "host_clock_attested": exchange.get("host_clock_attested") is True,
    }


def _queue_outcome(item: WalletResult) -> tuple[str, str | None]:
    """DONE only for a wallet whose pass ended cleanly; anything else says why."""
    if item.skipped_reason:
        return "SKIPPED", item.skipped_reason[:200]
    if item.budget_stopped:
        return "STOPPED", f"BUDGET:{item.budget_stopped}"[:200]
    if item.interrupted:
        return "STOPPED", item.interrupted[:200]
    if item.error:
        return "STOPPED", f"ERROR:{item.error}"[:200]
    return "DONE", None


async def _queue_state(
    session: AsyncSession, batch: UUID, address: str, state: str, note: str | None, now: datetime
) -> None:
    await session.execute(
        update(analysis_queue)
        .where(
            analysis_queue.c.batch_id == batch,
            analysis_queue.c.address == address,
            # A row a later manifest superseded stays superseded.
            analysis_queue.c.state != "SUPERSEDED",
        )
        .values(state=state, note=note, updated_at=now)
    )


__all__ = [
    "AnalysisRefused",
    "BudgetedPort",
    "CallRecord",
    "ProviderHalt",
    "ProviderPort",
    "ProviderUnavailable",
    "UNSUPPORTED_TRANSACTION_VERSION",
    "UnsupportedTransactionVersion",
    "RunReport",
    "RunStop",
    "WalletAnalyzer",
    "WalletResult",
    "stop_code",
]
