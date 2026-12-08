"""Service wallets: exchanges, bridges, routers, programs, custody, payment services.

A service role is an **attribute** with a source, an origin, provenance, an
evidence row, a verification status and a validity window — never a risk
level. It is recorded, corrected (a new row supersedes the old one) or
retracted; a row is never rewritten except to end it, so "what was known at
time T" can always be answered.

Effect elsewhere:
- the graph shows a service but never expands it, never uses it as a path
  middle and never counts it as a shared funder (`graph`);
- the analysis never follows a service as a funder (`analysis`).

A **potential hub** (a node above the edge cut) without a role is *not*
classified as an exchange here: it is only flagged by the graph, and the hub
limits apply with or without a label.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.solana.wallets.address import canonical
from src.solana.wallets.rules import (
    CHAIN,
    ClassificationRefused,
    EvidenceType,
    ServiceKind,
    Verification,
)
from src.solana.wallets.sql import service_roles
from src.solana.wallets.store import (
    EvidenceSpec,
    add_evidence,
    aware,
    bounded_content,
    bounded_text,
    service_addresses,
    service_role_in_force,
)

ORIGINS: Final = frozenset({"MANUAL", "EXTERNAL_DATASET", "FIXTURE"})
END_REASONS: Final = frozenset({"CORRECTED", "RETRACTED"})
MAX_ROLES_READ: Final = 100  # role rows shown per address


def _stored(value: datetime) -> datetime:
    """A time read back from the database (SQLite drops the zone; all are UTC)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class ServiceRoleSpec:
    address: str
    kind: ServiceKind
    label: str
    source_key: str
    origin: str
    actor: str
    reason: str
    known_at: datetime
    valid_from: datetime
    valid_until: datetime | None = None
    verification: Verification = Verification.EXTERNAL_UNVERIFIED
    provenance: Mapping[str, Any] = field(default_factory=dict)
    is_fixture: bool = False

    def check(self) -> None:
        canonical(self.address)
        ServiceKind(self.kind)
        aware(self.known_at)
        aware(self.valid_from)
        if self.valid_until is not None and aware(self.valid_until) <= self.valid_from:
            raise ClassificationRefused("A validity window ends after it starts")
        if self.origin not in ORIGINS:
            raise ClassificationRefused(f"Unknown origin {self.origin!r}")
        if self.is_fixture != (self.origin == "FIXTURE"):
            raise ClassificationRefused("Fixture roles have the FIXTURE origin, and only they")
        if not self.reason.strip() or not self.actor.strip():
            raise ClassificationRefused("A service role names its actor and reason")
        if not self.provenance:
            raise ClassificationRefused("A service role carries its provenance")


async def add_service_role(
    session: AsyncSession, spec: ServiceRoleSpec, *, supersedes: UUID | None = None
) -> UUID:
    spec.check()
    evidence_id, _ = await add_evidence(
        session,
        EvidenceSpec(
            evidence_type=EvidenceType.MANUAL_ASSESSMENT
            if spec.origin == "MANUAL"
            else EvidenceType.HISTORICAL_DATASET
            if spec.origin == "EXTERNAL_DATASET"
            else EvidenceType.DERIVED_OBSERVATION,
            source_key=spec.source_key,
            subject_kind="WALLET",
            subject=spec.address,
            known_at=spec.known_at,
            content={
                "service_kind": str(spec.kind),
                "label": bounded_text(spec.label, 120),
                "origin": spec.origin,
                "reason": bounded_text(spec.reason),
                "supersedes": None if supersedes is None else str(supersedes),
                "provenance": bounded_content(spec.provenance),
            },
            is_fixture=spec.is_fixture,
        ),
        spec.known_at,
    )
    role_id = uuid4()
    await session.execute(
        service_roles.insert().values(
            id=role_id,
            chain=CHAIN,
            address=spec.address,
            service_kind=str(spec.kind),
            label=bounded_text(spec.label, 120),
            source_key=spec.source_key,
            origin=spec.origin,
            provenance=bounded_content(spec.provenance),
            evidence_id=evidence_id,
            verification=str(spec.verification),
            valid_from=spec.valid_from,
            valid_until=spec.valid_until,
            known_at=spec.known_at,
            ended_at=None,
            end_reason=None,
            supersedes_id=supersedes,
            actor=bounded_text(spec.actor, 80),
            reason=bounded_text(spec.reason),
            is_fixture=spec.is_fixture,
        )
    )
    return role_id


async def _end(session: AsyncSession, role_id: UUID, reason: str, at: datetime) -> Any:
    aware(at)
    row = (
        await session.execute(
            select(service_roles).where(service_roles.c.id == role_id).with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise ClassificationRefused("Unknown service role")
    if row.ended_at is not None:
        raise ClassificationRefused(f"The service role was already {row.end_reason}")
    if at < _stored(row.known_at):
        raise ClassificationRefused("A role cannot end before it was known")
    await session.execute(
        update(service_roles)
        .where(service_roles.c.id == role_id, service_roles.c.ended_at.is_(None))
        .values(ended_at=at, end_reason=reason)
    )
    return row


async def correct_service_role(
    session: AsyncSession,
    role_id: UUID,
    *,
    kind: ServiceKind,
    label: str,
    actor: str,
    reason: str,
    at: datetime,
    provenance: Mapping[str, Any],
) -> UUID:
    """Ends the role as CORRECTED and records the corrected one, superseding it."""
    old = await _end(session, role_id, "CORRECTED", at)
    return await add_service_role(
        session,
        ServiceRoleSpec(
            address=old.address,
            kind=kind,
            label=label,
            source_key=old.source_key,
            origin=old.origin,
            actor=actor,
            reason=reason,
            known_at=at,
            valid_from=_stored(old.valid_from),
            valid_until=None if old.valid_until is None else _stored(old.valid_until),
            verification=Verification(old.verification),
            provenance=provenance,
            is_fixture=old.is_fixture,
        ),
        supersedes=role_id,
    )


async def retract_service_role(
    session: AsyncSession, role_id: UUID, *, actor: str, reason: str, at: datetime
) -> None:
    if not reason.strip() or not actor.strip():
        raise ClassificationRefused("A retraction names its actor and reason")
    await _end(session, role_id, "RETRACTED", at)


async def service_roles_of(
    session: AsyncSession, address: str, *, as_of: datetime | None = None
) -> list[dict[str, Any]]:
    """Every role row of an address known at `as_of` (history included), bounded."""
    query = select(service_roles).where(
        service_roles.c.chain == CHAIN, service_roles.c.address == address
    )
    if as_of is not None:
        query = query.where(service_roles.c.known_at <= as_of)
    rows = (
        await session.execute(
            query.order_by(service_roles.c.known_at, service_roles.c.id).limit(MAX_ROLES_READ)
        )
    ).all()
    active = {
        row
        for row in (
            await session.execute(
                select(service_roles.c.id).where(
                    service_roles.c.chain == CHAIN,
                    service_roles.c.address == address,
                    *service_role_in_force(as_of),
                )
            )
        ).scalars()
    }

    def ended(row: Any) -> bool:
        return row.ended_at is not None and (as_of is None or _stored(row.ended_at) <= as_of)

    return [
        {
            "id": str(row.id),
            "service_kind": row.service_kind,
            "label": row.label,
            "source_key": row.source_key,
            "origin": row.origin,
            "provenance": row.provenance,
            "verification": row.verification,
            "valid_from": _stored(row.valid_from).isoformat(),
            "valid_until": None
            if row.valid_until is None
            else _stored(row.valid_until).isoformat(),
            "known_at": _stored(row.known_at).isoformat(),
            "status": row.end_reason if ended(row) else "ACTIVE",
            "in_force": row.id in active,
            "supersedes_id": None if row.supersedes_id is None else str(row.supersedes_id),
            "actor": row.actor,
            "reason": row.reason,
            "is_fixture": row.is_fixture,
        }
        for row in rows
    ]


__all__ = [
    "END_REASONS",
    "service_addresses",
    "ORIGINS",
    "ServiceRoleSpec",
    "add_service_role",
    "correct_service_role",
    "retract_service_role",
    "service_addresses",
    "service_roles_of",
]
