"""Offline adapters for external historical datasets: bounded, claims only.

Supported: **SolRPDS** (Alhaidari et al., CODASPY 2025; CC BY 4.0;
https://github.com/DeFiLabX/SolRPDS). Its rows are liquidity-pool summaries
with a binary `INACTIVITY_STATUS` (`Active` / `Inactive`); the authors state
that inactivity is "a signal for suspicious behavior and not … definitive
evidence for rug pull". So a row becomes:

- one HISTORICAL_DATASET evidence row (the projected row, bounded), and
- one external label `SOLRPDS_ACTIVE` / `SOLRPDS_INACTIVE` on the token mint,
  verification EXTERNAL_UNVERIFIED,

and **never** an incident, a reputation level or a wallet. The dataset names
no creator or wallet, and its `MINT` column also holds quote tokens (wSOL,
USDC, USDT), which are skipped. Timestamps carry no zone in the dataset and
are kept as text.

Bounded: the file is refused above `MAX_FILE_BYTES`; at most `max_rows`
(≤ `MAX_ROWS`) rows are read; unknown headers refuse the file; each field is
length-capped. The data is read from a local file the operator supplied —
nothing is downloaded here. `known_at` is the import time: the system did not
know the label before (no look-ahead into a backtest).
"""

import asyncio
import csv
import hashlib
import io
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.programs import WRAPPED_SOL_MINT
from src.solana.wallets.address import AddressError, canonical
from src.solana.wallets.rules import EvidenceType, Verification, digest
from src.solana.wallets.sql import evidence, external_labels, launches, sources
from src.solana.wallets.store import (
    EvidenceSpec,
    SourceSpec,
    add_evidence,
    add_external_label,
    bounded_text,
    ensure_source,
    set_evidence_status,
    withdrawn_evidence,
)

MAX_FILE_BYTES: Final = 64 * 1024 * 1024
MAX_ROWS: Final = 20_000
MAX_FIELD: Final = 128
SOLRPDS_COLUMNS: Final = (
    "LIQUIDITY_POOL_ADDRESS",
    "MINT",
    "TOTAL_ADDED_LIQUIDITY",
    "TOTAL_REMOVED_LIQUIDITY",
    "NUM_LIQUIDITY_ADDS",
    "NUM_LIQUIDITY_REMOVES",
    "ADD_TO_REMOVE_RATIO",
    "LAST_POOL_ACTIVITY_TIMESTAMP",
    "FIRST_POOL_ACTIVITY_TIMESTAMP",
    "LAST_SWAP_TIMESTAMP",
    "LAST_SWAP_TX_ID",
    "INACTIVITY_STATUS",
)
QUOTE_MINTS: Final = frozenset(
    {
        WRAPPED_SOL_MINT,
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    }
)
STATUS_LABELS: Final = {"active": "SOLRPDS_ACTIVE", "inactive": "SOLRPDS_INACTIVE"}


class ExternalRefused(RuntimeError):
    """The file is outside the bounds or not the declared dataset."""


def _read_rows(path: Path, max_rows: int) -> tuple[str, int, list[list[str]], bool]:
    """Blocking file work (off the event loop): one bounded read of one handle, so
    the digest is the digest of exactly the bytes parsed."""
    if not path.is_file():
        raise ExternalRefused("Not a readable file")
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ExternalRefused(f"File is above {MAX_FILE_BYTES} bytes")
    file_sha = hashlib.sha256(data).hexdigest()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ExternalRefused("The file is not UTF-8 text") from error
    rows: list[list[str]] = []
    cut = False
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header = next(reader, None)
        if header is None or tuple(item.strip() for item in header) != SOLRPDS_COLUMNS:
            raise ExternalRefused("The header is not the SolRPDS column set")
        for line in reader:
            if len(rows) >= max_rows:
                cut = True
                break
            rows.append(line[: len(SOLRPDS_COLUMNS) + 1])  # extra fields mark it malformed
    except csv.Error as error:  # e.g. a field above the csv module's size limit
        raise ExternalRefused(f"Not a well-formed CSV file ({error})") from error
    return file_sha, len(data), rows, cut


async def import_external(
    sessions: async_sessionmaker[AsyncSession],
    *,
    dataset: str,
    path: Path,
    label: str,
    now: datetime,
    max_rows: int = 1000,
    fixture: bool = False,
) -> dict[str, Any]:
    """`fixture` is declared by the caller (never guessed from a file name)."""
    if dataset != "solrpds":
        raise ExternalRefused(f"Unknown dataset {dataset!r}")
    if not 1 <= max_rows <= MAX_ROWS:
        raise ExternalRefused(f"max_rows must be 1..{MAX_ROWS}")
    file_sha, size, rows, cut = await asyncio.to_thread(_read_rows, path, max_rows)
    source = SourceSpec(
        source_key=f"ext:solrpds:{file_sha[:24]}",
        kind="EXTERNAL_DATASET",
        label=label,
        fingerprint=file_sha,
        provenance={
            "dataset": "SolRPDS",
            "repository": "https://github.com/DeFiLabX/SolRPDS",
            "paper": "https://arxiv.org/abs/2504.07132",
            "file_name": bounded_text(path.name, 120),
            "file_sha256": file_sha,
            "file_bytes": size,
            "label_meaning": "INACTIVITY_STATUS: heuristic liquidity/activity signal, "
            "not a confirmed rug (authors' own wording)",
        },
        license="CC-BY-4.0",
        is_fixture=fixture,
    )
    counts: dict[str, int] = {"not_read_above_max_rows": 1} if cut else {}

    def bump(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    async with sessions() as session, session.begin():
        await ensure_source(session, source, now)
        for line in rows:
            bump("rows_read")
            if len(line) != len(SOLRPDS_COLUMNS):
                bump("skipped_malformed_row")
                continue
            record = {
                name: bounded_text(value.strip(), MAX_FIELD)
                for name, value in zip(SOLRPDS_COLUMNS, line, strict=True)
            }
            try:
                mint = canonical(record["MINT"])
                pool = canonical(record["LIQUIDITY_POOL_ADDRESS"])
            except AddressError:
                bump("skipped_invalid_address")
                continue
            if mint in QUOTE_MINTS:
                bump("skipped_quote_mint")
                continue
            status = STATUS_LABELS.get(record["INACTIVITY_STATUS"].lower())
            if status is None:
                bump("skipped_unknown_status")
                continue
            row_key = digest(record)
            evidence_id, created = await add_evidence(
                session,
                EvidenceSpec(
                    evidence_type=EvidenceType.HISTORICAL_DATASET,
                    source_key=source.source_key,
                    provider="SolRPDS",
                    subject_kind="LAUNCH",
                    subject=mint,
                    launch_mint=mint,
                    known_at=now,
                    content={"row": record, "row_key": row_key},
                    is_fixture=source.is_fixture,
                ),
                now,
            )
            bump("evidence_created" if created else "evidence_known")
            if await add_external_label(
                session,
                subject_kind="MINT",
                subject=mint,
                label=status,
                detail={
                    "pool": pool,
                    "inactivity_status": record["INACTIVITY_STATUS"],
                    "last_swap_tx_id": record["LAST_SWAP_TX_ID"],
                    "timestamps_zone": "NOT_STATED",
                },
                source_key=source.source_key,
                row_key=row_key,
                evidence_id=evidence_id,
                known_at=now,
            ):
                bump("labels_created")
            else:
                bump("labels_known")
    return {"source_key": source.source_key, "dataset": "SolRPDS", "counts": counts}


async def retract_import(
    sessions: async_sessionmaker[AsyncSession],
    source_key: str,
    *,
    reason: str,
    actor: str,
    at: datetime,
) -> int:
    """Withdraws every row of one imported file (e.g. the publisher retracted it).

    Nothing is deleted: each evidence row gets a RETRACTED status, so labels
    resting on it stop counting from `at` on, and a backtest before `at` still
    sees what was known then. Idempotent: already retracted rows are skipped."""
    if not source_key.startswith("ext:"):
        raise ExternalRefused("Only an external dataset import can be retracted here")
    async with sessions() as session, session.begin():
        known = (
            await session.execute(
                select(sources.c.source_key).where(sources.c.source_key == source_key)
            )
        ).scalar_one_or_none()
        if known is None:
            raise ExternalRefused("Unknown source")
        ids = list(
            (
                await session.execute(
                    select(evidence.c.id)
                    .where(evidence.c.source_key == source_key)
                    .order_by(evidence.c.id)
                    .limit(MAX_ROWS)
                )
            ).scalars()
        )
        gone = await withdrawn_evidence(session, ids)
        count = 0
        for evidence_id in ids:
            if evidence_id in gone:
                continue
            await set_evidence_status(
                session, evidence_id, Verification.RETRACTED, reason=reason, actor=actor, at=at
            )
            count += 1
    return count


async def external_summary(session: AsyncSession) -> dict[str, Any]:
    """Per imported file: rows, labels, retractions, duplicates across files and
    how many labelled mints are launches of this memory. Bounded aggregates."""
    label_rows = (
        await session.execute(
            select(
                external_labels.c.source_key,
                external_labels.c.row_key,
                external_labels.c.subject,
                external_labels.c.label,
                external_labels.c.evidence_id,
            )
            .order_by(external_labels.c.source_key, external_labels.c.row_key)
            .limit(MAX_ROWS)
        )
    ).all()
    withdrawn = await withdrawn_evidence(session, [row.evidence_id for row in label_rows])
    mints = sorted({row.subject for row in label_rows})
    matched: set[str] = set()
    for start in range(0, len(mints), 500):
        matched.update(
            (
                await session.execute(
                    select(launches.c.mint).where(launches.c.mint.in_(mints[start : start + 500]))
                )
            ).scalars()
        )
    seen: dict[str, int] = {}
    for row in label_rows:
        seen[row.row_key] = seen.get(row.row_key, 0) + 1
    by_source: dict[str, dict[str, Any]] = {}
    for row in label_rows:
        entry = by_source.setdefault(
            row.source_key, {"labels": 0, "retracted": 0, "duplicates_elsewhere": 0, "by_label": {}}
        )
        entry["labels"] += 1
        entry["by_label"][row.label] = entry["by_label"].get(row.label, 0) + 1
        if row.evidence_id in withdrawn:
            entry["retracted"] += 1
        if seen[row.row_key] > 1:
            entry["duplicates_elsewhere"] += 1
    return {
        "sources": by_source,
        "distinct_rows": len(seen),
        "rows_in_several_files": sum(1 for count in seen.values() if count > 1),
        "labelled_mints": len(mints),
        "labelled_mints_in_memory": len(matched),
        "incidents_from_external_data": 0,
        "truncated": len(label_rows) >= MAX_ROWS,
        "note": "An external label is a claim (EXTERNAL_UNVERIFIED): it never becomes an "
        "incident, a reputation level or a wallet by itself.",
    }


__all__ = [
    "MAX_FILE_BYTES",
    "MAX_ROWS",
    "SOLRPDS_COLUMNS",
    "ExternalRefused",
    "external_summary",
    "import_external",
    "retract_import",
]
