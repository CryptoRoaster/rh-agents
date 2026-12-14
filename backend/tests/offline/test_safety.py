"""SENTINEL admission, the LEDGER decision chain, the network lock and the import boundary."""

import ast
import json
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from src.agents.atlas import offline as atlas_offline
from src.core.models import (
    ExecutionTiming,
    HolderSnapshot,
    LiquiditySnapshot,
    MarketSnapshot,
    RiskContext,
    RiskLimits,
    RiskOutcome,
    SafetyStatus,
    Side,
    TokenSnapshot,
    TradeIntent,
    TradingMode,
)
from src.ledger.decisions import ChainBroken, DecisionLog, verify
from src.offline.boundary import NetworkBlocked, network_locked
from src.risk.admission import ISSUE_114_REASONS, AdmissionRequest, admit

NOW = datetime(2026, 12, 6, 19, 30, tzinfo=UTC)
BACKEND = Path(__file__).resolve().parents[2]


def _request(**changes: object) -> AdmissionRequest:
    base: dict[str, object] = {
        "asset_id": "solana:Mint",
        "mode": TradingMode.OBSERVE,
        "detected_at": NOW - timedelta(seconds=10),
        "decided_at": NOW,
        "correlation_id": uuid4(),
    }
    base.update(changes)
    return AdmissionRequest.model_validate(base)


def _market(asset: str = "solana:Mint") -> MarketSnapshot:
    correlation = uuid4()
    return MarketSnapshot(
        source="test",
        correlation_id=correlation,
        asset_id=asset,
        observed_at=NOW,
        price_usd=Decimal("1"),
        liquidity=LiquiditySnapshot(source="test", correlation_id=correlation, asset_id=asset),
        token=TokenSnapshot(
            source="test", correlation_id=correlation, asset_id=asset, symbol="T", decimals=6
        ),
        holders=HolderSnapshot(source="test", correlation_id=correlation, asset_id=asset),
    )


def _intent(asset: str = "solana:Mint") -> TradeIntent:
    """Test-built intent: in the system only the risk-request and exit services build one."""
    return TradeIntent(
        source="test",
        correlation_id=uuid4(),
        asset_id=asset,
        side=Side.BUY,
        quantity=Decimal("1"),
        signal_price=Decimal("1"),
        max_slippage_bps=Decimal("100"),
        mode=TradingMode.OBSERVE,
        timing=ExecutionTiming(detected_at=NOW - timedelta(seconds=10), decision_at=NOW),
    )


# --- SENTINEL admission -----------------------------------------------------------------


def test_an_incomplete_request_is_refused_and_never_approved() -> None:
    result = admit(_request(), RiskLimits(), now=NOW)
    assert result.outcome == RiskOutcome.REJECT and result.engine_evaluated is False
    assert result.reason_codes[:3] == (
        "MODE_NOT_EXECUTABLE",
        "MARKET_SNAPSHOT_UNAVAILABLE",
        "INTENT_SIZE_UNAVAILABLE",
    )
    # Even everything known and PASS cannot approve on the fallback path.
    complete = _request(
        mode=TradingMode.PAPER,
        token=SafetyStatus.PASS,
        routing=SafetyStatus.PASS,
        holders=SafetyStatus.PASS,
        holder_count=500,
        top_ten_fraction=Decimal("0.1"),
        liquidity_usd=Decimal("1000000"),
        context=RiskContext(
            cash_usd=Decimal(1),
            exposure_usd=Decimal(0),
            position_quantity=Decimal(0),
            daily_loss_usd=Decimal(0),
            accounting=SafetyStatus.PASS,
        ),
    )
    assert admit(complete, RiskLimits(), now=NOW).outcome == RiskOutcome.REJECT


def test_the_kill_switch_pauses_first() -> None:
    result = admit(_request(), RiskLimits(kill_switch=True), now=NOW)
    assert result.outcome == RiskOutcome.PAUSE_SYSTEM
    assert result.reason_codes[0] == "KILL_SWITCH"


def test_a_complete_request_is_judged_by_the_engine_itself() -> None:
    market = _market()
    result = admit(_request(market=market, intent=_intent()), RiskLimits(), now=NOW)
    assert result.engine_evaluated is True
    assert result.outcome == RiskOutcome.REJECT
    assert "MODE_NOT_EXECUTABLE" in result.reason_codes


def test_fallback_codes_are_the_engines_codes_for_the_same_unknowns() -> None:
    engine = admit(_request(market=_market(), intent=_intent()), RiskLimits(), now=NOW)
    fallback = admit(_request(), RiskLimits(), now=NOW)
    own = {"MARKET_SNAPSHOT_UNAVAILABLE", "INTENT_SIZE_UNAVAILABLE"}
    assert set(fallback.reason_codes) - own <= set(engine.reason_codes) | {
        "LIQUIDITY_UNKNOWN",
        "FDV_UNKNOWN",
    }
    assert {
        "HOLDER_METRICS_UNKNOWN",
        "SLIPPAGE_UNKNOWN",
        "FEES_UNKNOWN",
        "PORTFOLIO_DATA_UNKNOWN",
    } <= set(engine.reason_codes)


def test_limits_are_read_never_relaxed() -> None:
    over = _request(holder_count=100, top_ten_fraction=Decimal("0.36"))
    assert "HOLDER_CONCENTRATION_LIMIT" in admit(over, RiskLimits(), now=NOW).reason_codes
    at_limit = _request(holder_count=100, top_ten_fraction=Decimal("0.35"))
    assert "HOLDER_CONCENTRATION_LIMIT" not in admit(at_limit, RiskLimits(), now=NOW).reason_codes


def test_issue_114_reasons_are_labelled_and_still_block_a_sale() -> None:
    sale = admit(_request(side=Side.SELL), RiskLimits(), now=NOW)
    assert "HOLDERS_UNKNOWN" in sale.reason_codes and "HOLDER_METRICS_UNKNOWN" in sale.reason_codes
    assert set(sale.issue_114_reasons) <= ISSUE_114_REASONS and sale.issue_114_reasons
    assert sale.outcome == RiskOutcome.REJECT


# --- LEDGER decision protocol ------------------------------------------------------------


def _log(count: int = 3) -> DecisionLog:
    log = DecisionLog()
    for number in range(count):
        log.append({"case": number, "disposition": "DEFERRED"})
    return log


def test_the_chain_verifies_and_names_the_first_broken_entry() -> None:
    log = _log()
    assert verify(log.entries) == (3, log.head)
    edited = [dict(item) for item in log.entries]
    edited[1] = {**edited[1], "record": {"case": 1, "disposition": "APPROVED"}}
    with pytest.raises(ChainBroken) as error:
        verify(edited)
    assert error.value.sequence == 1
    with pytest.raises(ChainBroken):
        verify([log.entries[0], log.entries[2]])  # a removed entry
    with pytest.raises(ChainBroken):
        verify([log.entries[1], log.entries[0], log.entries[2]])  # reordered


@pytest.mark.parametrize("key", ["fill", "position", "pnl"])
def test_the_protocol_refuses_fills_and_results(key: str) -> None:
    with pytest.raises(ValueError):
        DecisionLog().append({key: 1})


# --- network lock ------------------------------------------------------------------------


def test_the_network_is_locked_inside_and_restored_after() -> None:
    with network_locked():
        with pytest.raises(NetworkBlocked):
            socket.create_connection(("127.0.0.1", 9))
        with pytest.raises(NetworkBlocked):
            socket.getaddrinfo("example.com", 443)
        with pytest.raises(NetworkBlocked):
            socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        local = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        local.close()
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.close()


# --- import boundary ---------------------------------------------------------------------

OFFLINE_SOURCES = [
    *sorted((BACKEND / "src" / "offline").glob("*.py")),
    *sorted((BACKEND / "src" / "agents").glob("*/offline.py")),
    BACKEND / "src" / "risk" / "admission.py",
    BACKEND / "src" / "ledger" / "decisions.py",
]
FORBIDDEN = (
    "src.execution",
    "src.runner",
    "src.casefill",
    "src.riskrequest",
    "src.paperexit",
    "src.supervisor",
    "src.reasoning",
    "src.codex_reasoning",
    "src.fast_reasoning",
    "src.solana",
    "src.data.database",
    "src.ledger.accounting",
    "src.localmodel",
    "httpx",
    "aiohttp",
    "requests",
    "urllib.request",
    "websockets",
    "anthropic",
    "openai",
    "web3",
    "solana",
    "solders",
    "nacl",
    "subprocess",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("path", OFFLINE_SOURCES, ids=lambda item: str(item.relative_to(BACKEND)))
def test_offline_code_imports_nothing_that_could_act(path: Path) -> None:
    for name in _imports(path):
        assert not any(name == item or name.startswith(item + ".") for item in FORBIDDEN), name


# Loaded transitively is allowed for typed protocols (src.reasoning.models and
# .provider are interfaces) and for HTTP libraries the EVM source adapters in the
# same agent packages import; never for a provider implementation, a model SDK, a
# test double, an executor or the Solana side. That a loaded HTTP library is never
# *used* is proven by running the whole replay under the network lock below.
TRANSITIVE = (
    "src.execution",
    "src.runner",
    "src.casefill",
    "src.riskrequest",
    "src.paperexit",
    "src.supervisor",
    "src.reasoning.anthropic_provider",
    "src.reasoning.fake",
    "src.localmodel",
    "src.codex_reasoning",
    "src.fast_reasoning",
    "src.solana",
    "src.ledger.accounting",
    "src.data.database",
    "anthropic",
    "openai",
    "web3",
)


def test_the_replay_loads_no_executor_provider_or_network_client_transitively() -> None:
    code = (
        "import sys, src.offline.replay, src.api.agents_app\n"
        f"forbidden = {list(TRANSITIVE)!r}\n"
        "bad = sorted(m for m in sys.modules\n"
        "             if any(m == p or m.startswith(p + '.') for p in forbidden))\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""


def test_the_rug_watch_thresholds_match_the_solana_rules() -> None:
    from src.solana.intelligence.rug import THRESHOLDS

    assert Decimal(atlas_offline.CREATOR_LAUNCHES_WATCH) == THRESHOLDS["creator_launches_watch"]
    assert atlas_offline.INITIAL_BUY_SHARE_WATCH == THRESHOLDS["initial_buy_share_watch"]
    assert (
        Decimal(atlas_offline.SHARED_FUNDER_CREATORS_WATCH) == THRESHOLDS["shared_funder_creators"]
    )


def test_a_whole_replay_runs_under_the_network_lock(tmp_path: Path) -> None:
    from src.offline import replay
    from src.offline.pipeline import ReplayConfig
    from tests.offline import builder

    bundle = tmp_path / "bundle.json"
    bundle.write_text(
        json.dumps(builder.raw([builder.launch("a"), builder.launch("b", detected=40)]))
    )
    with network_locked():  # nested: the replay installs its own lock as well
        outcome = replay.execute(bundle, tmp_path / "runs", ReplayConfig(), code_version="test")
    assert outcome["decisions"] == 4
    assert socket.socket is not None and socket.getaddrinfo.__name__ != "_refuse"
