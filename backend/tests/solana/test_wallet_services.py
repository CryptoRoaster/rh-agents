"""Service roles (provenance, validity, correction) and external dataset hygiene. Offline.

All addresses are SYNTHETIC. No provider and no download is used.
"""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from src.solana.wallets.external import external_summary, import_external, retract_import
from src.solana.wallets.graph import common_counterparties, neighbourhood
from src.solana.wallets.rules import ClassificationRefused, ServiceKind, Verification
from src.solana.wallets.services import (
    ServiceRoleSpec,
    add_service_role,
    correct_service_role,
    retract_service_role,
    service_addresses,
    service_roles_of,
)
from src.solana.wallets.sql import incidents, reputation, service_roles
from src.solana.wallets.store import SourceSpec, ensure_source
from tests.solana.test_wallet_intelligence import T0, _edge, _row, _solrpds, key

MANUAL = SourceSpec(
    source_key="manual:service-roles-test",
    kind="MANUAL",
    label="SYNTHETIC manual service roles",
    fingerprint="1" * 64,
    provenance={"note": "synthetic"},
    is_fixture=True,
)


def _spec(
    address: str, kind: ServiceKind = ServiceKind.EXCHANGE, **changes: object
) -> ServiceRoleSpec:
    values: dict[str, object] = {
        "address": address,
        "kind": kind,
        "label": "SYNTHETIC exchange hot wallet",
        "source_key": MANUAL.source_key,
        "origin": "FIXTURE",
        "actor": "test",
        "reason": "synthetic fixture",
        "known_at": T0,
        "valid_from": T0 - timedelta(days=30),
        "provenance": {"fixture": True},
        "is_fixture": True,
    }
    values.update(changes)
    return ServiceRoleSpec(**values)  # type: ignore[arg-type]


async def _source(sessions) -> None:
    async with sessions() as session, session.begin():
        await ensure_source(session, MANUAL, T0)


async def test_a_service_role_is_recorded_with_provenance_and_corrected_without_rewriting(
    wallet_sessions,
):
    await _source(wallet_sessions)
    hot = key("svc-hot")
    async with wallet_sessions() as session, session.begin():
        first = await add_service_role(session, _spec(hot))
    later = T0 + timedelta(hours=2)
    async with wallet_sessions() as session, session.begin():
        second = await correct_service_role(
            session,
            first,
            kind=ServiceKind.PAYMENT_SERVICE,
            label="SYNTHETIC payment processor",
            actor="test",
            reason="the operator corrected the kind",
            at=later,
            provenance={"fixture": True, "ticket": "synthetic"},
        )
    async with wallet_sessions() as session:
        now_roles = await service_roles_of(session, hot)
        then_roles = await service_roles_of(session, hot, as_of=T0 + timedelta(hours=1))
        assert await service_addresses(session, [hot]) == {hot}
        assert await service_addresses(session, [hot], as_of=T0 - timedelta(minutes=1)) == set()
    assert [(item["service_kind"], item["status"], item["in_force"]) for item in now_roles] == [
        ("EXCHANGE", "CORRECTED", False),
        ("PAYMENT_SERVICE", "ACTIVE", True),
    ]
    assert now_roles[1]["supersedes_id"] == str(first) and now_roles[1]["provenance"]
    assert [(item["service_kind"], item["status"]) for item in then_roles] == [
        ("EXCHANGE", "ACTIVE")
    ]
    async with wallet_sessions() as session, session.begin():
        with pytest.raises(ClassificationRefused, match="already"):
            await retract_service_role(session, first, actor="t", reason="again", at=later)
    async with wallet_sessions() as session, session.begin():
        await retract_service_role(
            session, second, actor="test", reason="not a service", at=later + timedelta(hours=1)
        )
    async with wallet_sessions() as session:
        assert await service_addresses(session, [hot]) == set()
        assert (
            await session.execute(select(func.count()).select_from(service_roles))
        ).scalar_one() == 2
        assert (
            await session.execute(select(func.count()).select_from(reputation))
        ).scalar_one() == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "GUESS"},
        {"origin": "MANUAL"},  # a fixture role must say so
        {"reason": " "},
        {"provenance": {}},
        {"valid_until": T0 - timedelta(days=31)},
        {"address": "not-an-address"},
    ],
)
async def test_a_service_role_without_its_provenance_is_refused(wallet_sessions, changes):
    await _source(wallet_sessions)
    with pytest.raises((ClassificationRefused, ValueError)):
        async with wallet_sessions() as session, session.begin():
            await add_service_role(
                session, _spec(str(changes.pop("address", key("svc-bad"))), **changes)
            )


async def test_an_expired_role_is_no_longer_in_force(wallet_sessions):
    await _source(wallet_sessions)
    bridge = key("svc-bridge")
    async with wallet_sessions() as session, session.begin():
        await add_service_role(
            session,
            _spec(bridge, ServiceKind.BRIDGE, valid_until=T0 + timedelta(days=1)),
        )
    async with wallet_sessions() as session:
        assert await service_addresses(session, [bridge], as_of=T0 + timedelta(hours=1)) == {bridge}
        assert await service_addresses(session, [bridge], as_of=T0 + timedelta(days=2)) == set()


async def test_a_service_role_stops_graph_expansion_and_shared_funder_claims(wallet_sessions):
    await _source(wallet_sessions)
    exchange, first, second, beyond = key("svc-x"), key("svc-a"), key("svc-b"), key("svc-far")
    await _edge(wallet_sessions, exchange, first, "svc-1")
    await _edge(wallet_sessions, exchange, second, "svc-2")
    await _edge(wallet_sessions, beyond, exchange, "svc-3")
    before = await common_counterparties(wallet_sessions, [first, second], role="funders")
    assert before["common"] == [exchange]
    async with wallet_sessions() as session, session.begin():
        await add_service_role(session, _spec(exchange, ServiceKind.EXCHANGE))
    after = await common_counterparties(wallet_sessions, [first, second], role="funders")
    assert after["common"] == []  # funded by the same exchange: not a shared funder
    around = await neighbourhood(wallet_sessions, first, depth=2)
    assert beyond not in {item["address"] for item in around["nodes"]}  # not expanded
    async with wallet_sessions() as session:
        assert (
            await session.execute(select(func.count()).select_from(incidents))
        ).scalar_one() == 0


async def test_unknown_service_kind_is_allowed_and_is_not_a_risk(wallet_sessions):
    await _source(wallet_sessions)
    custody = key("svc-unknown")
    async with wallet_sessions() as session, session.begin():
        await add_service_role(
            session, _spec(custody, ServiceKind.UNKNOWN, label="SYNTHETIC service")
        )
    async with wallet_sessions() as session:
        roles = await service_roles_of(session, custody)
    assert roles[0]["service_kind"] == "UNKNOWN" and roles[0]["verification"] == str(
        Verification.EXTERNAL_UNVERIFIED
    )
    assert {item.value for item in ServiceKind} >= {
        "EXCHANGE",
        "BRIDGE",
        "ROUTER",
        "PROGRAM",
        "CUSTODY",
        "PAYMENT_SERVICE",
        "UNKNOWN",
    }


# --- SolRPDS: dedup across files, provenance, retraction ---------------------------------


async def test_solrpds_rows_are_deduplicated_traced_and_retractable(
    tmp_path: Path, wallet_sessions
):
    shared = _row(key("ds-pool-1"), key("ds-token-1"), "Inactive")
    first = _solrpds(
        tmp_path / "solrpds-a.csv", [shared, _row(key("ds-pool-2"), key("ds-token-2"), "Active")]
    )
    second = _solrpds(tmp_path / "solrpds-b.csv", [shared])
    a = await import_external(
        wallet_sessions, dataset="solrpds", path=first, label="A", now=T0, fixture=True
    )
    b = await import_external(
        wallet_sessions, dataset="solrpds", path=second, label="B", now=T0, fixture=True
    )
    async with wallet_sessions() as session:
        summary = await external_summary(session)
    assert summary["distinct_rows"] == 2 and summary["rows_in_several_files"] == 1
    assert summary["sources"][a["source_key"]]["duplicates_elsewhere"] == 1
    assert summary["incidents_from_external_data"] == 0
    later = T0 + timedelta(days=1)
    assert (
        await retract_import(
            wallet_sessions,
            b["source_key"],
            reason="publisher withdrew file",
            actor="test",
            at=later,
        )
        == 1
    )
    assert (
        await retract_import(
            wallet_sessions, b["source_key"], reason="again", actor="test", at=later
        )
        == 0
    )
    async with wallet_sessions() as session:
        summary = await external_summary(session)
    assert summary["sources"][b["source_key"]]["retracted"] == 1
    assert summary["sources"][a["source_key"]]["retracted"] == 0  # the other file's claim stands
    with pytest.raises(Exception, match="external"):
        await retract_import(wallet_sessions, MANUAL.source_key, reason="x", actor="t", at=later)


async def test_a_historical_graph_uses_the_service_roles_known_then(wallet_sessions):
    await _source(wallet_sessions)
    exchange, first, second = key("svc-then-x"), key("svc-then-a"), key("svc-then-b")
    await _edge(wallet_sessions, exchange, first, "svc-then-1")
    await _edge(wallet_sessions, exchange, second, "svc-then-2")
    async with wallet_sessions() as session, session.begin():
        await add_service_role(session, _spec(exchange, known_at=T0 + timedelta(days=1)))
    earlier = await common_counterparties(
        wallet_sessions, [first, second], role="funders", as_of=T0 + timedelta(hours=1)
    )
    assert earlier["common"] == [exchange]  # the later role does not reach back
    later = await common_counterparties(
        wallet_sessions, [first, second], role="funders", as_of=T0 + timedelta(days=2)
    )
    assert later["common"] == []


async def test_a_retraction_dated_ahead_takes_effect_at_its_date(wallet_sessions):
    await _source(wallet_sessions)
    wallet = key("svc-ahead")
    async with wallet_sessions() as session, session.begin():
        await add_service_role(session, _spec(wallet, known_at=T0 - timedelta(days=1)))
    async with wallet_sessions() as session, session.begin():
        (role_id,) = (
            await session.execute(
                select(service_roles.c.id).where(service_roles.c.address == wallet)
            )
        ).scalars()
        await retract_service_role(
            session, role_id, actor="test", reason="synthetic", at=T0 + timedelta(days=3650)
        )
    async with wallet_sessions() as session:
        # Now and an explicit `as_of` now agree: the role ends only at its date.
        assert await service_addresses(session, [wallet]) == {wallet}
        assert await service_addresses(session, [wallet], as_of=T0 + timedelta(days=3651)) == set()


async def test_a_real_lookup_ignores_synthetic_service_roles(wallet_sessions):
    await _source(wallet_sessions)
    wallet = key("svc-synthetic")
    async with wallet_sessions() as session, session.begin():
        await add_service_role(session, _spec(wallet))
    async with wallet_sessions() as session:
        assert await service_addresses(session, [wallet]) == {wallet}
        assert await service_addresses(session, [wallet], include_fixture=False) == set()
