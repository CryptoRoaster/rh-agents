"""The selection of the first live wallet funding pilot: bounded, reproducible, checked.

RH_SOLANA_WALLET_GRAPH_LIVE_01 analyses at most 25 creators: the **20** with
the highest priority and **5** drawn by a seeded hash from the rest (the
comparison sample, seed `wg01-pilot-sample`). Only on-chain verified creators
that are signing keys, never a synthetic wallet in a real selection (and only
synthetic ones in a fixture selection), no duplicates.

The selection is written down as a manifest: each creator with why it was
chosen (priority and reasons, or comparison sample), its verification and
history status, the seed, the effective limits, and a sha256 digest over the
selection itself (not over when or where it was made, so two copies of the
same memory give the same digest). The run reads its addresses **only** from
a manifest that verifies — digest, counts, limits, kind — and that still
matches the memory; it never extends the primary selection.

Further limits that the run (not this file) enforces: one funder per creator,
one hop (no funders of funders), at most 50 distinct addresses, 450 requests,
5,000 reserved credits, 30 minutes.
"""

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.solana.wallets.address import AddressError, AddressKind, canonical
from src.solana.wallets.history import LEAN_PILOT, Coverage, hard_maximum
from src.solana.wallets.priority import QueueEntry, candidates, select_queue
from src.solana.wallets.rules import CHAIN, Verification, canonical_json
from src.solana.wallets.sql import analysis_checkpoints, analysis_queue, wallets

MANIFEST_VERSION: Final = "wallet-graph-pilot-v1"
MANIFEST_TAG: Final = "PILOT_MANIFEST"
PILOT_SEED: Final = "wg01-pilot-sample"


@dataclass(frozen=True)
class PilotLimits:
    priority: int = 20
    sample: int = 5
    primaries: int = 25
    max_total_addresses: int = 50
    max_funders_per_creator: int = 1
    max_hops: int = 1
    max_requests: int = 450
    max_reserved_credits: int = 5_000
    max_duration_seconds: int = 1_800
    max_eur: int = 0
    profile: str = LEAN_PILOT.name

    def __post_init__(self) -> None:
        if self.priority + self.sample != self.primaries:
            raise ValueError("The pilot is its priority picks plus its sample")
        worst = hard_maximum(LEAN_PILOT, self.primaries)
        if worst["requests"] > self.max_requests or worst["reserved_credits"] > (
            self.max_reserved_credits
        ):
            raise ValueError("The profile's hard maximum exceeds the pilot's caps")
        if worst["wallets"] > self.max_total_addresses:
            raise ValueError("The profile can reach more addresses than the pilot allows")


PILOT_LIMITS: Final = PilotLimits()


class ManifestRefused(ValueError):
    """The manifest is not a valid pilot selection: the run does not start."""


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    """sha256 over the selection: version, kind, seed, limits, entries."""
    selection = {
        name: manifest[name] for name in ("manifest_version", "kind", "seed", "limits", "entries")
    }
    return hashlib.sha256(canonical_json(selection).encode()).hexdigest()


async def _eligible(session: AsyncSession, now: datetime, *, fixture: bool) -> list[QueueEntry]:
    found = await candidates(session, now)
    if not found:
        return []
    rows = {
        row.address: row
        for row in (
            await session.execute(
                select(wallets.c.address, wallets.c.is_fixture, wallets.c.verification).where(
                    wallets.c.chain == CHAIN,
                    wallets.c.address.in_([item.address for item in found]),
                )
            )
        ).all()
    }
    return [
        item
        for item in found
        if item.address in rows
        and bool(rows[item.address].is_fixture) == fixture
        and rows[item.address].verification == Verification.VERIFIED_ONCHAIN.value
    ]


async def build_manifest(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    seed: str = PILOT_SEED,
    fixture: bool = False,
    database: str,
    limits: PilotLimits = PILOT_LIMITS,
) -> dict[str, Any]:
    """The pilot selection as a manifest, and its creators queued as one batch."""
    if not seed or len(seed) > 80:
        raise ManifestRefused("A seed is 1..80 characters")
    async with sessions.begin() as session:
        eligible = await _eligible(session, now, fixture=fixture)
        chosen = select_queue(eligible, limit=limits.priority, sample_size=limits.sample, seed=seed)
        addresses = [item.address for item in chosen]
        details = {
            row.address: row
            for row in (
                await session.execute(
                    select(
                        wallets.c.address,
                        wallets.c.address_kind,
                        wallets.c.verification,
                        wallets.c.creator_launches,
                    ).where(wallets.c.chain == CHAIN, wallets.c.address.in_(addresses or [""]))
                )
            ).all()
        }
        coverage = {
            row.address: row.coverage
            for row in (
                await session.execute(
                    select(analysis_checkpoints.c.address, analysis_checkpoints.c.coverage).where(
                        analysis_checkpoints.c.chain == CHAIN,
                        analysis_checkpoints.c.address.in_(addresses or [""]),
                    )
                )
            ).all()
        }
        entries = []
        for rank, item in enumerate(chosen, start=1):
            row = details[item.address]
            entries.append(
                {
                    "rank": rank,
                    "address": item.address,
                    "selection": "COMPARISON_SAMPLE" if item.comparison_sample else "PRIORITY",
                    "priority": item.priority,
                    "reasons": list(item.reasons),
                    "address_kind": row.address_kind,
                    "verification": row.verification,
                    "creator_launches": int(row.creator_launches),
                    "history_status": coverage.get(item.address, Coverage.ANALYSIS_PENDING.value),
                }
            )
        batch = uuid4()
        manifest: dict[str, Any] = {
            "manifest_version": MANIFEST_VERSION,
            "kind": "FIXTURE" if fixture else "REAL",
            "seed": seed,
            "limits": asdict(limits),
            "entries": entries,
            # Not part of the digest: when, where and under which queue batch.
            "created_at": now.isoformat(),
            "wallet_database": database,
            "queue_batch": str(batch),
            "counts": {
                "eligible": len(eligible),
                "priority": sum(1 for item in chosen if not item.comparison_sample),
                "comparison_sample": sum(1 for item in chosen if item.comparison_sample),
                "total": len(chosen),
            },
            "rule": "top 20 verified signing-key creators by priority (ties by address), plus 5 "
            "from the rest ordered by sha256(seed|address); launch mode is never a reason",
        }
        manifest["digest"] = manifest_digest(manifest)
        # Checked before anything is queued: a refused manifest leaves no batch.
        verify_manifest(manifest, expect_fixture=fixture, limits=limits)
        # A new manifest supersedes what earlier batches left QUEUED (a stopped
        # run's creators that were never reached): the new batch is the one
        # open selection. Rows an earlier run finished, stopped or skipped
        # keep their state and note (that run's evidence).
        await session.execute(
            update(analysis_queue)
            .where(analysis_queue.c.chain == CHAIN, analysis_queue.c.state == "QUEUED")
            .values(
                state="SUPERSEDED",
                note=f"SUPERSEDED_BY_MANIFEST:{manifest['digest'][:16]}:{batch}",
                updated_at=now,
            )
        )
        # Each queued creator carries the manifest it was chosen for (digest and
        # rank, in `reasons`, which no run rewrites): a manifest is accepted only
        # with exactly this batch.
        for rank, item in enumerate(chosen, start=1):
            await session.execute(
                analysis_queue.insert().values(
                    id=uuid4(),
                    batch_id=batch,
                    chain=CHAIN,
                    address=item.address,
                    priority=item.priority,
                    reasons=[*item.reasons, manifest_tag(manifest["digest"], rank)],
                    comparison_sample=item.comparison_sample,
                    state="QUEUED",
                    note="PILOT_MANIFEST",
                    enqueued_at=now,
                    updated_at=now,
                )
            )
    return manifest


def verify_manifest(
    manifest: Mapping[str, Any], *, expect_fixture: bool, limits: PilotLimits = PILOT_LIMITS
) -> list[str]:
    """The manifest's addresses, in order, if it is exactly a valid pilot selection."""
    try:
        if manifest.get("manifest_version") != MANIFEST_VERSION:
            raise ManifestRefused("MANIFEST_VERSION")
        if manifest.get("kind") != ("FIXTURE" if expect_fixture else "REAL"):
            raise ManifestRefused("MANIFEST_KIND")
        if manifest.get("limits") != asdict(limits):
            raise ManifestRefused("MANIFEST_LIMITS")
        if manifest.get("digest") != manifest_digest(manifest):
            raise ManifestRefused("MANIFEST_DIGEST")
        entries: Sequence[Mapping[str, Any]] = manifest["entries"]
    except (KeyError, TypeError, AttributeError):
        raise ManifestRefused("MANIFEST_MALFORMED") from None
    if not isinstance(entries, list) or not 0 < len(entries) <= limits.primaries:
        raise ManifestRefused("MANIFEST_SIZE")
    addresses: list[str] = []
    priority = sample = 0
    for item in entries:
        try:
            address = canonical(item["address"])
        except (AddressError, KeyError, TypeError):
            raise ManifestRefused("MANIFEST_ADDRESS") from None
        if address in addresses:
            raise ManifestRefused("MANIFEST_DUPLICATE")
        if item.get("address_kind") != AddressKind.SIGNING_KEY.value:
            raise ManifestRefused("MANIFEST_NOT_A_SIGNING_KEY")
        if item.get("verification") != Verification.VERIFIED_ONCHAIN.value:
            raise ManifestRefused("MANIFEST_NOT_VERIFIED")
        selection = item.get("selection")
        if selection == "PRIORITY":
            if sample:  # priority picks come first
                raise ManifestRefused("MANIFEST_ORDER")
            priority += 1
        elif selection == "COMPARISON_SAMPLE":
            sample += 1
        else:
            raise ManifestRefused("MANIFEST_SELECTION")
        addresses.append(address)
    if priority > limits.priority or sample > limits.sample:
        raise ManifestRefused("MANIFEST_SPLIT")
    return addresses


async def verify_against_memory(
    sessions: async_sessionmaker[AsyncSession], addresses: Sequence[str], *, fixture: bool
) -> None:
    """Every selected creator is still a verified signing-key creator of the right kind."""
    async with sessions() as session:
        rows = {
            row.address: row
            for row in (
                await session.execute(
                    select(
                        wallets.c.address,
                        wallets.c.address_kind,
                        wallets.c.verification,
                        wallets.c.creator_launches,
                        wallets.c.is_fixture,
                    ).where(wallets.c.chain == CHAIN, wallets.c.address.in_(list(addresses)))
                )
            ).all()
        }
    for address in addresses:
        row = rows.get(address)
        if (
            row is None
            or row.address_kind != AddressKind.SIGNING_KEY.value
            or row.verification != Verification.VERIFIED_ONCHAIN.value
            or int(row.creator_launches) < 1
            or bool(row.is_fixture) != fixture
        ):
            raise ManifestRefused("MANIFEST_DOES_NOT_MATCH_THE_MEMORY")


def manifest_tag(digest: str, rank: int) -> str:
    """The mark a queued creator carries: the manifest and its place in it."""
    return f"{MANIFEST_TAG}:{digest}:{rank}"


async def verify_against_queue(
    sessions: async_sessionmaker[AsyncSession], manifest: Mapping[str, Any]
) -> None:
    """The manifest is the selection that was made: its entries are exactly the
    queue batch `build_manifest` wrote with it — address, sample flag, and the
    manifest's digest and rank on every row. A manifest edited afterwards (even
    with a recomputed digest, reordered, or pointed at another batch such as
    one from `build-queue`) is refused."""
    batch = queue_batch(manifest)
    if batch is None:
        raise ManifestRefused("MANIFEST_WITHOUT_QUEUE_BATCH")
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    analysis_queue.c.address,
                    analysis_queue.c.comparison_sample,
                    analysis_queue.c.reasons,
                    analysis_queue.c.state,
                ).where(analysis_queue.c.batch_id == batch, analysis_queue.c.chain == CHAIN)
            )
        ).all()
    if any(row.state == "SUPERSEDED" for row in rows):
        # A later manifest replaced this one: only the newest selection runs.
        raise ManifestRefused("MANIFEST_SUPERSEDED")
    digest = str(manifest["digest"])

    def tags(reasons: Any) -> list[str]:
        items = reasons if isinstance(reasons, list) else []
        return [item for item in items if str(item).startswith(MANIFEST_TAG + ":")]

    queued = {row.address: (bool(row.comparison_sample), tuple(tags(row.reasons))) for row in rows}
    try:
        stated = {
            str(item["address"]): (
                item["selection"] == "COMPARISON_SAMPLE",
                (manifest_tag(digest, int(item["rank"])),),
            )
            for item in manifest["entries"]
        }
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ManifestRefused("MANIFEST_MALFORMED") from None
    if len(rows) != len(queued) or queued != stated:
        raise ManifestRefused("MANIFEST_DOES_NOT_MATCH_THE_QUEUE")


def queue_batch(manifest: Mapping[str, Any]) -> UUID | None:
    value = manifest.get("queue_batch")
    try:
        return None if value is None else UUID(str(value))
    except ValueError:
        raise ManifestRefused("MANIFEST_QUEUE_BATCH") from None


__all__ = [
    "MANIFEST_VERSION",
    "PILOT_LIMITS",
    "PILOT_SEED",
    "ManifestRefused",
    "PilotLimits",
    "build_manifest",
    "manifest_digest",
    "manifest_tag",
    "queue_batch",
    "verify_against_memory",
    "verify_against_queue",
    "verify_manifest",
]
