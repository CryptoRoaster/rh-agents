"""Observed curve trades: an offline import of recorded stream journals.

The stream pilots recorded every `logsNotification` of the curves they
followed (`<pilot>/live/journal.jsonl`, format `rh-stream-paper-live/1`). Each
successful transaction's pump.fun `TradeEvent`s name the wallet, the mint, the
side, the amounts, the fees and the curve reserves after the trade. This module
turns those recordings into `wi_trades` rows of the wallet memory, offline:
**no provider is called**, the journal is only read.

Decoding reuses the stream code: `transactions.from_logs_notification` and
`extract_events` find the events, `tradestream.decode_trade` reads them with
the pinned layout. Nothing is re-implemented here.

The import is built to be stopped at any moment:

- Lines are processed in batches. A batch's trades, rejects and the journal's
  progress (`wi_trade_import_progress`: bytes and lines done, a sha256 over the
  bytes done) are committed in **one** transaction. An interrupted import
  resumes after the last committed line; a committed line is never processed
  again. A journal whose processed bytes changed is refused (`SOURCE_CHANGED`).
- A trade's key is its identity in its transaction (signature, event index):
  inserts are ON CONFLICT DO NOTHING, so the same trade in two journals (two
  pilots followed the same curve) or a repeated batch adds no duplicate.
- A line that is no JSON, an envelope that does not parse, an event that does
  not decode: each becomes a `wi_trade_rejects` row with its reason and the
  import goes on. Failed transactions are counted and never stored.
- The progress row is advanced only from the state this run read
  (compare-and-set): two imports of one journal cannot both commit a batch.
- A trailing line without its newline (a journal still being written) is left
  for a later run.
"""

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast
from uuid import uuid4

from sqlalchemy import CursorResult, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana import transactions as tx
from src.solana.layouts import LayoutError
from src.solana.live.tradestream import TRADE_DISCRIMINATOR, Side, StreamTrade, decode_trade
from src.solana.programs import PUMP_FUN_PROGRAM
from src.solana.wallets.sql import (
    import_runs,
    sources,
    trade_import_progress,
    trade_rejects,
    trades,
)

CHAIN: Final = "solana"
DECODER: Final = "pump-trade-v1"
RULES_VERSION: Final = "wi-trades-v1"
SOURCE_KIND: Final = "STREAM_JOURNAL"
JOURNAL_FORMAT: Final = "rh-stream-paper-live/1"
JOURNAL_GLOB: Final = "stream-paper-pilot-*/live/journal.jsonl"
BATCH_LINES: Final = 500
RUNNING: Final = "RUNNING"
COMPLETE: Final = "COMPLETE"
LINE: Final = -1  # a reject of the whole line, not of one event
_HASH_CHUNK: Final = 1 << 20


class TradeImportRefused(RuntimeError):
    """The journal cannot be imported as it stands (never partly guessed)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class JournalSource:
    source_key: str
    label: str
    path: Path
    fingerprint: str
    provenance: dict[str, Any]


@dataclass
class JournalReport:
    source_key: str
    label: str
    status: str  # COMPLETE / INTERRUPTED / ALREADY_COMPLETE
    resumed_from_line: int
    lines_done: int
    batches: int
    counts: dict[str, int] = field(default_factory=dict)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _rowcount(result: Any) -> int:
    return int(cast(CursorResult[Any], result).rowcount)


def _insert(session: AsyncSession, table: Any) -> Any:
    bind = session.bind
    return (pg_insert if bind.dialect.name == "postgresql" else sqlite_insert)(table)


def journal_source(path: Path) -> JournalSource:
    """A journal's identity: its run id (from the `progress.json` beside it)
    when known, else the sha256 of its first line. Both survive the journal
    growing, unlike a hash over the whole file."""
    path = path.resolve()
    if not path.is_file():
        raise TradeImportRefused("JOURNAL_MISSING")
    with path.open("rb") as handle:
        first = handle.readline()
    if not first.endswith(b"\n"):
        raise TradeImportRefused("JOURNAL_EMPTY")
    fingerprint = hashlib.sha256(first).hexdigest()
    run_id = approval_id = None
    progress = path.parent / "progress.json"
    if progress.is_file():
        try:
            state = json.loads(progress.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if isinstance(state, dict):
            run_id = state.get("run_id") if isinstance(state.get("run_id"), str) else None
            found = state.get("approval_id")
            approval_id = found if isinstance(found, str) else None
    label = path.parent.parent.name[:80]
    key = f"journal:{run_id}" if run_id else f"journal:sha256:{fingerprint[:40]}"
    return JournalSource(
        source_key=key[:80],
        label=label,
        path=path,
        fingerprint=fingerprint,
        provenance={
            "note": "Recorded stream journal, imported offline; no provider was called.",
            "format": JOURNAL_FORMAT,
            "path": str(path),
            "run_id": run_id,
            "approval_id": approval_id,
            "fingerprint_basis": "sha256 of the first journal line",
        },
    )


def find_journals(root: Path) -> list[Path]:
    """Every recorded stream journal under `root`, oldest pilot first."""
    return sorted(root.glob(JOURNAL_GLOB))


# --- decoding ---------------------------------------------------------------------


@dataclass(frozen=True)
class LineResult:
    kind: str  # the journal entry kind, or INVALID
    failed_tx: bool = False
    trades: tuple[StreamTrade, ...] = ()
    rejects: tuple[tuple[int, str], ...] = ()  # (item, reason)
    incomplete: bool = False  # the log was cut or not readable: a trade may be missing


def decode_line(raw: bytes) -> LineResult:
    """One journal line: its successful pump.fun TradeEvents, or why not."""
    try:
        document = json.loads(raw)
    except ValueError:
        return LineResult("INVALID", rejects=((LINE, "INVALID_JSON"),))
    entry = document.get("entry") if isinstance(document, dict) else None
    if not isinstance(entry, dict):
        return LineResult("INVALID", rejects=((LINE, "NO_ENTRY"),))
    kind = str(entry.get("kind"))[:30]
    if kind != "logs":
        return LineResult(kind)
    notification = entry.get("raw")
    if not isinstance(notification, dict):
        return LineResult(kind, rejects=((LINE, "ENVELOPE_INVALID"),))
    try:
        received = _utc(datetime.fromisoformat(str(entry.get("received_at"))))
    except (ValueError, TypeError):
        return LineResult(kind, rejects=((LINE, "ENVELOPE_INVALID"),))
    return decode_notification(notification, received, kind=kind)


def decode_notification(
    notification: Mapping[str, Any], received: datetime, *, kind: str = "logs"
) -> LineResult:
    """One `logsNotification` result: its successful pump.fun TradeEvents (the
    journal import and the live discovery read them the same way)."""
    try:
        envelope = tx.from_logs_notification(
            dict(notification), received_at=_utc(received), is_fixture=False
        )
    except (tx.PayloadError, ValueError, TypeError, AttributeError):
        return LineResult(kind, rejects=((LINE, "ENVELOPE_INVALID"),))
    if envelope.failed:
        return LineResult(kind, failed_tx=True)
    extraction = tx.extract_events(envelope)
    found: list[StreamTrade] = []
    rejects: list[tuple[int, str]] = []
    for event in extraction.events:
        if event.carrier is not tx.Carrier.LOG_DATA:
            continue
        if event.program_id != PUMP_FUN_PROGRAM or event.payload[:8] != TRADE_DISCRIMINATOR:
            continue
        try:
            found.append(
                decode_trade(
                    event, signature=envelope.signature, slot=envelope.slot, received_at=received
                )
            )
        except (LayoutError, ValueError, KeyError, OverflowError):
            rejects.append((event.index, "TRADE_DECODE_FAILED"))
    return LineResult(
        kind, trades=tuple(found), rejects=tuple(rejects),
        incomplete=bool(extraction.flags) or not tx.log_is_whole(envelope.logs),
    )  # fmt: skip


def trade_row(
    trade: StreamTrade, *, source_key: str, imported_at: datetime, is_fixture: bool
) -> dict[str, Any]:
    return {
        "chain": CHAIN,
        "signature": trade.signature,
        "event_index": trade.index,
        "event_digest": trade.digest,
        "slot": trade.slot,
        "event_time": trade.event_time,
        "wallet": trade.trader,
        "mint": trade.mint,
        "side": trade.side.value,
        "quote_mint": trade.quote_mint,
        "quote_amount": trade.sol_amount,
        "token_amount": trade.token_amount,
        "fee": trade.fee,
        "fee_bps": trade.fee_bps,
        "creator_fee": trade.creator_fee,
        "creator_fee_bps": trade.creator_fee_bps,
        "virtual_quote_reserves": trade.post.virtual_sol,
        "virtual_token_reserves": trade.post.virtual_token,
        "real_quote_reserves": trade.real_sol_reserves,
        "real_token_reserves": trade.real_token_reserves,
        "curve_kind": "MAYHEM" if trade.mayhem else "STANDARD",
        "ix_name": trade.ix_name[:40],
        "decoder": DECODER,
        "source_key": source_key,
        "known_at": trade.received_at,
        "imported_at": imported_at,
        "is_fixture": is_fixture,
    }


# --- import -----------------------------------------------------------------------

COUNT_KEYS: Final = (
    "lines",
    "logs_frames",
    "failed_tx",
    "trade_events",
    "trades_new",
    "trades_known",
    "rejects",
    "other_entries",
)


def _lines(handle: Any, offset: int) -> Iterator[tuple[int, bytes]]:
    """(end offset, line) for every complete line from `offset` on."""
    handle.seek(offset)
    position = offset
    for raw in handle:
        if not raw.endswith(b"\n"):
            return  # still being written: left for a later run
        position += len(raw)
        yield position, raw


def _prefix_hash(path: Path, length: int) -> Any:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(_HASH_CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    if remaining:
        raise TradeImportRefused("SOURCE_TRUNCATED")
    return digest


async def _register(
    sessions: async_sessionmaker[AsyncSession],
    source: JournalSource,
    *,
    now: datetime,
    is_fixture: bool,
) -> Any:
    async with sessions.begin() as session:
        await session.execute(
            _insert(session, sources)
            .values(
                source_key=source.source_key,
                kind=SOURCE_KIND,
                label=source.label,
                fingerprint=source.fingerprint,
                provenance=source.provenance,
                license=None,
                first_imported_at=now,
                is_fixture=is_fixture,
            )
            .on_conflict_do_nothing(index_elements=["source_key"])
        )
        known = (
            await session.execute(select(sources).where(sources.c.source_key == source.source_key))
        ).one()
        if known.kind != SOURCE_KIND or known.fingerprint != source.fingerprint:
            raise TradeImportRefused("SOURCE_KEY_CONFLICT")
        progress = (
            await session.execute(
                select(trade_import_progress).where(
                    trade_import_progress.c.source_key == source.source_key
                )
            )
        ).one_or_none()
        if progress is None:
            empty = hashlib.sha256().hexdigest()
            await session.execute(
                trade_import_progress.insert().values(
                    source_key=source.source_key,
                    path=str(source.path)[:400],
                    bytes_done=0,
                    lines_done=0,
                    prefix_sha256=empty,
                    status=RUNNING,
                    counts={key: 0 for key in COUNT_KEYS},
                    started_at=now,
                    updated_at=now,
                    finished_at=None,
                    is_fixture=is_fixture,
                )
            )
            progress = (
                await session.execute(
                    select(trade_import_progress).where(
                        trade_import_progress.c.source_key == source.source_key
                    )
                )
            ).one()
    return progress


async def _commit_batch(
    sessions: async_sessionmaker[AsyncSession],
    source: JournalSource,
    *,
    expected_bytes: int,
    bytes_done: int,
    lines_done: int,
    prefix_sha256: str,
    rows: Sequence[dict[str, Any]],
    rejects: Sequence[dict[str, Any]],
    counts: dict[str, int],
    complete: bool,
    now: datetime,
) -> tuple[int, int]:
    """One transaction: the batch's trades and rejects, then the progress
    (only if no other run advanced it meanwhile). Returns (new, known)."""
    new = known = 0
    async with sessions.begin() as session:
        for row in rows:
            result = await session.execute(
                _insert(session, trades)
                .values(**row)
                .on_conflict_do_nothing(index_elements=["chain", "signature", "event_index"])
            )
            if _rowcount(result) == 1:
                new += 1
            else:
                known += 1
        for reject in rejects:
            await session.execute(
                _insert(session, trade_rejects)
                .values(**reject)
                .on_conflict_do_nothing(index_elements=["source_key", "line_no", "item"])
            )
        counts["trades_new"] += new
        counts["trades_known"] += known
        moved = await session.execute(
            update(trade_import_progress)
            .where(
                trade_import_progress.c.source_key == source.source_key,
                trade_import_progress.c.bytes_done == expected_bytes,
            )
            .values(
                bytes_done=bytes_done,
                lines_done=lines_done,
                prefix_sha256=prefix_sha256,
                counts=dict(counts),
                status=COMPLETE if complete else RUNNING,
                updated_at=now,
                finished_at=now if complete else None,
            )
        )
        if _rowcount(moved) != 1:
            raise TradeImportRefused("CONCURRENT_IMPORT")
    return new, known


async def import_journal(
    sessions: async_sessionmaker[AsyncSession],
    path: Path,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    batch_lines: int = BATCH_LINES,
    max_batches: int | None = None,
    is_fixture: bool = False,
) -> JournalReport:
    """Import one journal from where its last committed batch ended.

    `max_batches` stops after that many committed batches (an operator's
    bounded step, and the tests' interruption); the next call resumes."""
    if batch_lines < 1:
        raise TradeImportRefused("BATCH_SIZE_INVALID")
    source = journal_source(path)
    started = now()
    progress = await _register(sessions, source, now=started, is_fixture=is_fixture)
    counts = {key: int((progress.counts or {}).get(key, 0)) for key in COUNT_KEYS}
    offset, lines_done = int(progress.bytes_done), int(progress.lines_done)
    size = source.path.stat().st_size
    if size < offset:
        raise TradeImportRefused("SOURCE_TRUNCATED")
    digest = _prefix_hash(source.path, offset)
    if digest.hexdigest() != progress.prefix_sha256:
        raise TradeImportRefused("SOURCE_CHANGED")
    report = JournalReport(
        source_key=source.source_key,
        label=source.label,
        status="ALREADY_COMPLETE",
        resumed_from_line=lines_done,
        lines_done=lines_done,
        batches=0,
        counts=counts,
    )
    if progress.status == COMPLETE and size == offset:
        return report
    run_id = uuid4()
    async with sessions.begin() as session:
        await session.execute(
            import_runs.insert().values(
                run_id=run_id,
                source_key=source.source_key,
                started_at=started,
                finished_at=None,
                status=RUNNING,
                rules_version=RULES_VERSION,
                limits={"batch_lines": batch_lines, "max_batches": max_batches},
                counts={"resumed_from_line": lines_done},
                truncated=False,
            )
        )
    expected = offset
    rows: list[dict[str, Any]] = []
    rejects: list[dict[str, Any]] = []
    pending = 0
    status = "INTERRUPTED"
    with source.path.open("rb") as handle:
        lines = _lines(handle, offset)
        while True:
            last_end = expected
            exhausted = True
            for end, raw in lines:
                digest.update(raw)
                lines_done += 1
                pending += 1
                last_end = end
                counts["lines"] += 1
                _account(
                    decode_line(raw),
                    raw,
                    line_no=lines_done,
                    counts=counts,
                    rows=rows,
                    rejects=rejects,
                    source_key=source.source_key,
                    at=started,
                    is_fixture=is_fixture,
                )
                if pending >= batch_lines:
                    exhausted = False
                    break
            at_end = exhausted and last_end == source.path.stat().st_size
            if pending:
                await _commit_batch(
                    sessions,
                    source,
                    expected_bytes=expected,
                    bytes_done=last_end,
                    lines_done=lines_done,
                    prefix_sha256=digest.hexdigest(),
                    rows=rows,
                    rejects=rejects,
                    counts=counts,
                    complete=at_end,
                    now=now(),
                )
                expected = last_end
                report.batches += 1
                rows, rejects, pending = [], [], 0
            elif at_end:
                await _finish(sessions, source.source_key, now())
            if exhausted:
                status = COMPLETE if at_end else "PARTIAL_LINE"
                break
            if max_batches is not None and report.batches >= max_batches:
                break
    report.status = status
    report.lines_done = lines_done
    async with sessions.begin() as session:
        await session.execute(
            update(import_runs)
            .where(import_runs.c.run_id == run_id)
            .values(
                finished_at=now(),
                status="COMPLETED" if status == COMPLETE else status,
                counts={**counts, "resumed_from_line": report.resumed_from_line},
                truncated=status != COMPLETE,
            )
        )
    return report


async def _finish(
    sessions: async_sessionmaker[AsyncSession], source_key: str, at: datetime
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(trade_import_progress)
            .where(trade_import_progress.c.source_key == source_key)
            .values(status=COMPLETE, finished_at=at, updated_at=at)
        )


def _account(
    result: LineResult,
    raw: bytes,
    *,
    line_no: int,
    counts: dict[str, int],
    rows: list[dict[str, Any]],
    rejects: list[dict[str, Any]],
    source_key: str,
    at: datetime,
    is_fixture: bool,
) -> None:
    if result.kind == "logs":
        counts["logs_frames"] += 1
    elif result.kind != "INVALID":
        counts["other_entries"] += 1
    if result.failed_tx:
        counts["failed_tx"] += 1
    counts["trade_events"] += len(result.trades)
    rows.extend(
        trade_row(trade, source_key=source_key, imported_at=at, is_fixture=is_fixture)
        for trade in result.trades
    )
    if result.rejects:
        line_sha = hashlib.sha256(raw).hexdigest()
        for item, reason in result.rejects:
            counts["rejects"] += 1
            rejects.append(
                {
                    "source_key": source_key,
                    "line_no": line_no,
                    "item": item,
                    "reason": reason,
                    "line_sha256": line_sha,
                    "at": at,
                    "is_fixture": is_fixture,
                }
            )


async def import_journals(
    sessions: async_sessionmaker[AsyncSession],
    paths: Iterable[Path],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    batch_lines: int = BATCH_LINES,
    max_batches: int | None = None,
) -> list[JournalReport]:
    """Each journal in turn; a refused journal is reported, the rest go on."""
    reports: list[JournalReport] = []
    budget = max_batches
    for path in paths:
        if budget is not None and budget <= 0:
            break
        try:
            report = await import_journal(
                sessions, path, now=now, batch_lines=batch_lines, max_batches=budget
            )
        except TradeImportRefused as refused:
            reports.append(
                JournalReport(
                    source_key=f"refused:{path.parent.parent.name}"[:80],
                    label=path.parent.parent.name,
                    status=f"REFUSED:{refused.code}",
                    resumed_from_line=0,
                    lines_done=0,
                    batches=0,
                )
            )
            continue
        reports.append(report)
        if budget is not None:
            budget -= report.batches
    return reports


def report_document(reports: Sequence[JournalReport]) -> dict[str, Any]:
    totals = {key: 0 for key in COUNT_KEYS}
    for report in reports:
        for key in COUNT_KEYS:
            totals[key] += int(report.counts.get(key, 0))
    return {
        "journals": [
            {
                "source_key": r.source_key,
                "label": r.label,
                "status": r.status,
                "resumed_from_line": r.resumed_from_line,
                "lines_done": r.lines_done,
                "batches": r.batches,
                "counts": r.counts,
            }
            for r in reports
        ],
        "totals_over_journals": totals,
        "provider_calls": 0,
    }


__all__ = [
    "BATCH_LINES",
    "COMPLETE",
    "DECODER",
    "JournalReport",
    "JournalSource",
    "LineResult",
    "Side",
    "TradeImportRefused",
    "decode_line",
    "decode_notification",
    "find_journals",
    "import_journal",
    "import_journals",
    "journal_source",
    "report_document",
    "trade_row",
]
