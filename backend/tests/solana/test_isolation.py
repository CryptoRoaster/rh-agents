"""Discovery stays apart from trading, and Robinhood's paths stay as they were."""

import ast
import inspect
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.core.config import Settings
from src.core.models import RiskLimits, RiskOutcome
from src.data.tables import Base
from src.risk.engine import evaluate
from src.solana.discovery.sql import SCHEMA
from src.solana.discovery.sql import metadata as solana_metadata
from tests.solana.fixture_builder import key

SRC = Path(__file__).resolve().parents[2] / "src"
SOLANA = SRC / "solana"
# Trading, signing and transport: none of it may be reachable from discovery.
FORBIDDEN = (
    "src.risk",
    "src.execution",
    "src.ledger",
    "src.orchestration",
    "src.runner",
    "src.agents",
    "src.api",
    "src.supervisor",
    "src.reasoning",
    "src.codex_reasoning",
    "src.fast_reasoning",
    "src.scout",
    "httpx",
    "websockets",
    "requests",
    "aiohttp",
    "socket",
    "solana",
    "solders",
    "nacl",
    "cryptography",
    "anthropic",
)


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


@pytest.mark.parametrize(
    "path", sorted(SOLANA.rglob("*.py")), ids=lambda p: str(p.relative_to(SRC))
)
def test_discovery_reaches_no_trading_signing_or_network_module(path):
    for name in _imports(path):
        assert not any(name == item or name.startswith(f"{item}.") for item in FORBIDDEN), name


def test_nothing_outside_the_solana_package_imports_it():
    for path in SRC.rglob("*.py"):
        if SOLANA in path.parents:
            continue
        assert not any(name.startswith("src.solana") for name in _imports(path)), path


def test_solana_tables_are_outside_the_robinhood_migration_metadata():
    """No Alembic revision, no change to the head the runtime preflight expects."""
    robinhood = set(Base.metadata.tables)
    assert not any(name.startswith("solana") or SCHEMA in name for name in robinhood)
    assert all(table.schema == SCHEMA for table in solana_metadata.tables.values())
    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    assert not any("solana" in path.read_text().lower() for path in versions.glob("*.py"))


def test_the_runtime_still_refuses_solana_as_a_market_chain():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://localhost/rh_agents",
            market_chains="solana",
        )


def test_risk_evaluation_takes_no_score():
    assert "score" not in "".join(inspect.signature(evaluate).parameters)


def test_a_solana_buy_is_refused_fail_closed_by_sentinel(intent, market, context, now):
    """However a launch scored, a BUY without LP-control evidence cannot pass.

    The market below is the shared approving fixture moved to a Solana asset
    id; only the LP-control evidence is absent, as it is for every Solana pool
    (no Solana LP-control derivation exists). SENTINEL refuses it.
    """
    asset = f"solana:mainnet-beta:{key('mint-A')}"
    nested = {
        name: getattr(market, name).model_copy(update={"asset_id": asset})
        for name in ("token", "liquidity", "holders")
    }
    solana_market = market.model_copy(update={"asset_id": asset, "lp_control": None, **nested})
    solana_intent = intent.model_copy(update={"asset_id": asset})
    assert evaluate(intent, market, context, RiskLimits(), now=now).outcome == RiskOutcome.APPROVE
    decision = evaluate(solana_intent, solana_market, context, RiskLimits(), now=now)
    assert decision.outcome == RiskOutcome.REJECT
    assert "LP_CONTROL_UNKNOWN" in decision.reason_codes
    assert decision.max_additional_notional_usd == 0
