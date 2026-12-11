"""The point-in-time evidence export: what leaves, what never does, and where it may go."""

import asyncio
import json
import stat
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.solana.intelligence import export
from src.solana.intelligence.runs import windows
from src.solana.persistence import IsolationError
from tests.solana.test_cost_optimization import _record
from tests.solana.test_intelligence import NEW, T0


def _rows(**parts: Any) -> export.Rows:
    record = _record("A", detected=T0 + timedelta(seconds=5)).model_copy(
        update={
            "phase": "MIGRATED",
            "liquidity_quote_raw": 999,
            "creator": "CreatorFilledLater",
            "missing_at_detection": ("creator", "price"),
        }
    )
    base: dict[str, Any] = {
        "discovery_schema": 3,
        "runs": windows([NEW]),
        "launches": [record],
        "claims": [
            {
                "launch_id": record.id,
                "provider": "PUMPPORTAL",
                "kind": "NEW_TOKEN",
                "stated_commitment": "processed",
                "received_at": T0 + timedelta(seconds=5),
                "facts": {"creator": "Stated"},
                "is_fixture": False,
            }
        ],
        "snapshots": [
            {
                "launch_id": record.id,
                "kind": "MINT",
                "purpose": "DISCOVERY",
                "status": "DECODED",
                "slot": 7,
                "read_at": T0 + timedelta(seconds=20),
                "provider": "HELIUS_FREE",
                "facts": {"mint_authority": None},
            }
        ],
        "windows": [
            {
                "launch_id": record.id,
                "window_seconds": 300,
                "due_at": T0 + timedelta(seconds=305),
                "status": "MEASURED",
                "measured_at": T0 + timedelta(seconds=306),
                "measurement": {"price_change": "-0.5"},
            }
        ],
    }
    base.update(parts)
    return export.Rows(**base)


def test_the_bundle_keeps_both_clocks_and_never_the_latest_state() -> None:
    bundle = export.build(_rows(), exported_at=T0 + timedelta(days=1))
    launch = bundle["launches"][0]
    for leaked in ("phase", "price", "liquidity_quote_raw", "flags", "latest_slot", "creator"):
        assert leaked not in launch  # overwritten or filled in after detection
    assert launch["missing_at_detection"] == ["creator", "price"]
    kinds = [item["kind"] for item in launch["observations"]]
    assert kinds == ["NEW_TOKEN_CLAIM", "MINT_READ"]  # ordered by the time we knew them
    assert all(item["known_at"] for item in launch["observations"])
    assert launch["observations"][0]["basis"] == "PROVIDER_STATED"
    assert launch["observations"][1]["basis"] == "MEASURED"
    # Outcomes live apart from the launches, so a replay can withhold them whole.
    assert "outcomes" not in launch and bundle["outcomes"][0]["window_seconds"] == 300
    assert bundle["outcomes"][0]["quality"] is None  # no stored DQ entry: stays unassessed
    assert bundle["wallet"] == {"available": False}
    assert bundle["runs"][0]["label"] == "LIVE03"


def test_the_digest_covers_content_not_the_export_time() -> None:
    rows = _rows()
    first = export.build(rows, exported_at=T0)
    second = export.build(rows, exported_at=T0 + timedelta(hours=3))
    assert first["content_sha256"] == second["content_sha256"]
    rows.windows = []
    changed = export.build(rows, exported_at=T0)
    assert changed["content_sha256"] != first["content_sha256"]


def test_only_value_edges_and_creator_roles_leave_the_wallet_memory() -> None:
    rows = _rows(
        wallet_schema=4,
        edges=[
            {
                "source_address": "F",
                "target_address": "C",
                "relation": "FUNDING_PROVEN",
                "amount_raw": 10,
                "occurred_at": T0 - timedelta(days=30),
                "known_at": T0 + timedelta(days=2),
                "finality": "FINALIZED",
                "evidence_quality": "HIGH",
                "is_fixture": False,
            }
        ],
    )
    bundle = export.build(rows, exported_at=T0)
    edge = bundle["wallet"]["funding_edges"][0]
    assert edge["occurred_at"] < edge["known_at"]  # both clocks survive
    assert export.FUNDING_RELATIONS == ("FUNDING_PROVEN", "SOL_TRANSFER")


def test_only_a_marked_copy_may_be_read(tmp_path: Path) -> None:
    environ = {
        "SOLANA_DISCOVERY_DATABASE_URL": "postgresql+asyncpg://u@/solana_discovery_live02?host=/x"
    }
    with pytest.raises(IsolationError, match="marked copy"):
        asyncio.run(export.export(tmp_path / "out.json", environ))
    assert not (tmp_path / "out.json").exists()


def test_the_file_never_lands_in_the_repository(tmp_path: Path) -> None:
    with pytest.raises(export.ExportRefused):
        export.target_path(str(export.REPOSITORY / "backend" / "bundle.json"))
    assert export.main(["--out", str(export.REPOSITORY / "bundle.json")], {}) == 2
    path = export.target_path(str(tmp_path / "bundle.json"))
    export.write(path, {"format": export.FORMAT})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"format": export.FORMAT}


async def test_the_reader_works_on_a_migrated_observation_schema(
    live_sessions: async_sessionmaker[Any],
) -> None:
    rows = await export.read_discovery(live_sessions, 3)
    assert rows.launches == [] and rows.claims == [] and rows.scores == []
    bundle = export.build(rows, exported_at=T0)
    assert bundle["format"] == export.FORMAT and bundle["launches"] == []
