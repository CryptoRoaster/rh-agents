"""Bounded gap recovery after a reconnect, and finality checks.

**Backfill.** After a reconnect (or a restart with a stored checkpoint) the
signatures the program saw since the checkpoint are listed once
(`getSignaturesForAddress … until=<checkpoint>`, at most
`max_backfill_signatures`), failed ones are skipped without a fetch, already
recorded ones are skipped, and at most `max_backfill_transactions` of the rest
are fetched (`getTransaction`) oldest first and ingested. What could not be
fetched is reported, never assumed empty: a gap at least as long as the list
limit is `unbounded`, a gap longer than the fetch cap is `truncated`.

**Finality.** Launches are recorded at `confirmed`. Their first signatures are
checked later in batches (`getSignatureStatuses`, up to 256 per request, one
request per sweep): `finalized` → FINALIZED (or FAILED with an error); unknown
to the cluster after the grace period → DROPPED, a reorganisation suspect.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from src.solana.discovery.ingest import DiscoveryIngest
from src.solana.live.budget import Budget
from src.solana.live.rpc import RpcClient, RpcError
from src.solana.live.state import Checkpoint, FinalityStatus, ObserverState
from src.solana.transactions import EnvelopeKind


@dataclass
class BackfillReport:
    listed: int = 0
    failed_skipped: int = 0
    already_seen: int = 0
    fetched: int = 0
    not_found: int = 0
    not_fetched: int = 0
    unbounded: bool = False
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


async def backfill(
    *,
    rpc: RpcClient,
    budget: Budget,
    ingest: DiscoveryIngest,
    state: ObserverState,
    checkpoint: Checkpoint,
    network: str,
    program: str,
    commitment: str,
    now: datetime,
    is_fixture: bool,
) -> BackfillReport:
    report = BackfillReport()
    limit = budget.limits.max_backfill_signatures
    try:
        listed = await rpc.get_signatures_for_address(
            program, until=checkpoint.last_signature, limit=limit, commitment=commitment
        )
    except RpcError as error:
        report.errors.append(error.code)
        if error.fatal:
            raise
        return report
    if not isinstance(listed, list):
        report.errors.append("SIGNATURE_LIST_MALFORMED")
        return report
    if len(listed) > limit:
        report.errors.append("SIGNATURE_LIST_OVER_LIMIT")
        listed = listed[:limit]  # newest first: the overflow is the oldest part
    report.listed = len(listed)
    report.unbounded = len(listed) >= limit
    pending: list[str] = []
    for item in reversed(listed):  # the provider lists newest first
        if not isinstance(item, dict) or not isinstance(item.get("signature"), str):
            report.errors.append("SIGNATURE_ENTRY_MALFORMED")
            continue
        if item.get("err") is not None:
            report.failed_skipped += 1
            continue
        pending.append(item["signature"])
    seen = await state.seen_signatures(network, pending)
    report.already_seen = len(seen)
    for signature in (item for item in pending if item not in seen):
        if not budget.backfill_transaction():
            report.not_fetched += 1
            continue
        try:
            result = await rpc.get_transaction(signature, commitment=commitment)
        except RpcError as error:
            report.errors.append(error.code)
            if error.fatal:
                raise
            continue
        if result is None:
            report.not_found += 1
            continue
        report.fetched += 1
        await ingest.ingest_payload(
            EnvelopeKind.GET_TRANSACTION, result, received_at=now, is_fixture=is_fixture
        )
    return report


@dataclass
class FinalityReport:
    checked: int = 0
    finalized: int = 0
    failed: int = 0
    dropped: int = 0
    unverified: int = 0
    still_pending: int = 0
    errors: list[str] = field(default_factory=list)


STATUS_CACHE: Final = timedelta(seconds=90)


async def check_finality(
    *,
    rpc: RpcClient,
    state: ObserverState,
    commitment: str,
    now: datetime,
    min_age: timedelta = timedelta(seconds=20),
    drop_after: timedelta = timedelta(seconds=120),
    limit: int = 256,
    since: datetime | None = None,
) -> FinalityReport:
    """One batched `getSignatureStatuses` (1..256 signatures) for open launches.

    Without `searchTransactionHistory` (which Helius bills at 10 credits) a
    node answers from its recent-status cache only. So `null` means "unknown
    to the cluster" only while the signature is young: a signature that got a
    `null` inside `STATUS_CACHE` and is still unknown after `drop_after` is
    DROPPED (reorg suspect); one first checked after the cache had passed it is
    UNVERIFIED — its finality stays UNKNOWN, never assumed.

    `since`: only launches first detected at or after it (a run scoped to its
    own launches never checks, or rewrites, an earlier run's signatures).
    """
    report = FinalityReport()
    await state.track_new_launches(commitment=commitment, now=now, since=since)
    batch = await state.unfinalized(older_than=now - min_age, limit=limit, since=since)
    if not batch:
        return report
    try:
        answer = await rpc.get_signature_statuses([signature for _, signature, _, _ in batch])
    except RpcError as error:
        report.errors.append(error.code)
        if error.fatal:
            raise
        return report
    values = answer.get("value") if isinstance(answer, dict) else None
    if not isinstance(values, list) or len(values) != len(batch):
        report.errors.append("STATUS_LIST_MALFORMED")
        return report
    for (network, signature, first_seen, checks), status in zip(batch, values, strict=True):
        report.checked += 1
        age = now - first_seen
        if status is None:
            if age >= drop_after:
                final = FinalityStatus.DROPPED if checks > 0 else FinalityStatus.UNVERIFIED
                await state.set_finality(network, signature, final, now=now)
                if final == FinalityStatus.DROPPED:
                    report.dropped += 1
                else:
                    report.unverified += 1
            elif age <= STATUS_CACHE:
                await state.mark_checked(network, signature, now=now)
                report.still_pending += 1
            else:
                report.still_pending += 1
            continue
        if not isinstance(status, dict):
            report.errors.append("STATUS_ENTRY_MALFORMED")
            continue
        level = status.get("confirmationStatus")
        if level != "finalized":
            if level == "confirmed":
                await state.set_finality(network, signature, FinalityStatus.CONFIRMED, now=now)
            else:
                await state.mark_checked(network, signature, now=now)
            report.still_pending += 1
            continue
        final = FinalityStatus.FAILED if status.get("err") is not None else FinalityStatus.FINALIZED
        await state.set_finality(network, signature, final, now=now)
        if final == FinalityStatus.FAILED:
            report.failed += 1
        else:
            report.finalized += 1
    return report


__all__ = ["BackfillReport", "FinalityReport", "backfill", "check_finality"]
