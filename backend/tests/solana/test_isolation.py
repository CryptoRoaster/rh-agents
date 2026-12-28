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
    "urllib.request",
    "http.client",
    "ssl",
    "subprocess",
    "solana",
    "solders",
    "nacl",
    "cryptography",
    "anthropic",
)
NETWORK = frozenset(
    {"httpx", "websockets", "requests", "aiohttp", "socket", "urllib.request", "http.client", "ssl"}
)
# Stage 02: the one module allowed to open connections. Everything else in the
# package stays network-free; this module itself stays free of trading,
# signing and model access.
NETWORK_MODULE = SOLANA / "live" / "net.py"
# The wallet pilot launcher: the one other module that may start a process,
# and only `ps` and `lsof` (its exclusivity scan), with fixed argument lists.
PILOT_LAUNCHER = SOLANA / "wallets" / "live.py"
CALIBRATION_LAUNCHER = SOLANA / "live" / "calibration.py"
VERSION_PROBE_LAUNCHER = SOLANA / "live" / "version_probe.py"
STREAM_PROBE_LAUNCHER = SOLANA / "live" / "stream_probe.py"
STREAM_PILOT_LAUNCHER = SOLANA / "live" / "stream_pilot.py"
# The event-driven operation's free discovery (RH-EVENT-DRIVEN-PAPER-TRADING-01):
# PumpPortal `subscribeNewToken` only; imports the network module once, in its
# command, after the series directory and the kill switch are checked.
EVENT_WATCH = SOLANA / "live" / "eventwatch.py"
# The continuous trade history enrichment window (RH-WALLET-CONTINUOUS-ENRICHMENT-01).
ENRICHMENT_LAUNCHER = SOLANA / "wallets" / "enrichseries.py"
DISCOVERY_RUNNER = SOLANA / "wallets" / "operation.py"
# The observation of open signals (RH-RESEARCH-DATA-QUALITY-01): its account reads
# and its one subscription, each only after the operator's activation.
OBSERVE_READER = SOLANA / "wallets" / "observe" / "reader.py"
OBSERVE_SERVICE = SOLANA / "wallets" / "observe" / "service.py"
# The independent monitor: `ps` for the controller's identity, and the command an
# operator approved as the way out for a message. It opens no connection itself.
MONITOR_COLLECT = SOLANA / "wallets" / "monitor" / "collect.py"
MONITOR_RUN = SOLANA / "wallets" / "monitor" / "run.py"
# The PumpPortal connection probe: imports the network module once, inside its
# one authorised series, after every check.
PROBE = SOLANA / "live" / "probe.py"
# The observer watchdog: it may start `ps` only (the observer's identity check).
WATCHDOG = SOLANA / "live" / "watchdog.py"
# The code-version proof of a live run: it may start `git` only (read-only).
CODE_VERSION = SOLANA / "live" / "codeversion.py"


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
    allowed = (
        NETWORK
        if path == NETWORK_MODULE
        else frozenset({"subprocess"})
        if path in {PILOT_LAUNCHER, WATCHDOG, CODE_VERSION, MONITOR_COLLECT, MONITOR_RUN}
        else frozenset()
    )
    for name in _imports(path):
        assert not any(
            (name == item or name.startswith(f"{item}.")) and item not in allowed
            for item in FORBIDDEN
        ), name


def test_only_the_approved_live_command_imports_the_network_module():
    """`live.net` is imported nowhere at module level, and only by `run` lazily."""
    importers = []
    for path in SOLANA.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "src.solana.live":
                if any(alias.name == "net" for alias in node.names):
                    importers.append((path, node))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [node.module] if isinstance(node, ast.ImportFrom) else []
                names += [alias.name for alias in node.names]
                assert "src.solana.live.net" not in names, path
    # Two approved branches import it: `live` (approval 01) and
    # `discovery-live` (approval 02), each after its approval check; the
    # wallet pilot launcher once, on its real path after every check; and the
    # one-time cost calibration's block once, likewise; the one-time
    # transaction-version diagnostic's run once, likewise; the one-time market
    # stream probe's run once, likewise; the stream paper pilot's run once,
    # likewise.
    assert {path for path, _ in importers} == {
        SOLANA / "live" / "run.py",
        PILOT_LAUNCHER,
        CALIBRATION_LAUNCHER,
        VERSION_PROBE_LAUNCHER,
        STREAM_PROBE_LAUNCHER,
        STREAM_PILOT_LAUNCHER,
        PROBE,
        EVENT_WATCH,
        ENRICHMENT_LAUNCHER,
        DISCOVERY_RUNNER,
        OBSERVE_READER,
        OBSERVE_SERVICE,
    }
    assert sum(1 for path, _ in importers if path == PILOT_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == CALIBRATION_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == PROBE) == 1
    assert sum(1 for path, _ in importers if path == VERSION_PROBE_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == STREAM_PROBE_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == STREAM_PILOT_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == EVENT_WATCH) == 1
    assert sum(1 for path, _ in importers if path == ENRICHMENT_LAUNCHER) == 1
    assert sum(1 for path, _ in importers if path == DISCOVERY_RUNNER) == 1
    assert len(importers) == 13
    # The observation imports it past the operator's activation (the service) and
    # past the attested clock (the reader), and after the key file: never at
    # module level.
    for path, start, checks in (
        (OBSERVE_SERVICE, "async def run_observation(", ("operate.day_limit(", "load_key(key")),
        (OBSERVE_READER, "def helius_reader(", ("host_clock_evidence(", "load_key(key")),
    ):
        body = path.read_text()
        assert sum(1 for found, _ in importers if found == path) == 1
        top = {ast.dump(item) for item in ast.parse(body).body}
        assert all(ast.dump(node) not in top for found, node in importers if found == path)
        body = body[body.index(start) :]
        where = body.index("from src.solana.live import net")
        assert all(body.index(check) < where for check in checks)
    importers = [i for i in importers if i[0] not in {OBSERVE_READER, OBSERVE_SERVICE}]
    # The continuous discovery imports it lazily inside `run_discovery`, past
    # the key file, never at module level.
    runner = DISCOVERY_RUNNER.read_text()
    runner_tree = ast.parse(runner)
    for path, node in importers:
        if path == DISCOVERY_RUNNER:
            assert ast.dump(node) not in {ast.dump(item) for item in runner_tree.body}
    discovery = runner[runner.index("async def run_discovery(") :]
    assert discovery.index("endpoint = load_key(") < discovery.index(
        "from src.solana.live import net"
    )
    importers = [item for item in importers if item[0] != DISCOVERY_RUNNER]
    # The enrichment window imports it lazily, past the window's activation,
    # the host clock attestation and the key file, never at module level.
    enrichment = ENRICHMENT_LAUNCHER.read_text()
    enrichment_tree = ast.parse(enrichment)
    for path, node in importers:
        if path == ENRICHMENT_LAUNCHER:
            assert ast.dump(node) not in {ast.dump(item) for item in enrichment_tree.body}
    window = enrichment[enrichment.index("async def real_window(") :]
    window = window[: window.index("\n# -- ")]
    window_import = window.index("from src.solana.live import net")
    assert all(
        window.index(item) < window_import
        for item in (
            "WINDOW_NOT_ACTIVE",
            "host_clock_evidence(",
            "endpoint = load_key(",
            "_quiet_transport_logs()",
        )
    )
    importers = [item for item in importers if item[0] != ENRICHMENT_LAUNCHER]
    watch = EVENT_WATCH.read_text()
    watch_tree = ast.parse(watch)
    for path, node in importers:
        if path == EVENT_WATCH:
            assert ast.dump(node) not in {ast.dump(item) for item in watch_tree.body}
    watch_command = watch[watch.index("async def run(argv") :]
    watch_import = watch_command.index("from src.solana.live import net")
    assert all(
        watch_command.index(item) < watch_import
        for item in ("SERIES_DIR_MISSING", "STOP_FILE_PRESENT")
    )
    assert "subscribeTokenTrade" not in watch and "api-key" not in watch.lower()
    importers = [item for item in importers if item[0] != EVENT_WATCH]
    for launcher in (STREAM_PROBE_LAUNCHER, STREAM_PILOT_LAUNCHER):
        stream_probe = launcher.read_text()
        stream_tree = ast.parse(stream_probe)
        for path, node in importers:
            if path == launcher:
                assert ast.dump(node) not in {ast.dump(item) for item in stream_tree.body}
        stream_run = stream_probe[stream_probe.index("async def run_live(") :]
        stream_run = stream_run[: stream_run.index("\ndef ")]
        stream_import = stream_run.index("from src.solana.live import net")
        assert all(
            stream_run.index(item) < stream_import
            for item in (
                "SIMULATION_HOOKS_ON_A_REAL_RUN",
                "code_version(environ)",
                "info = check_approval(",
                "NOT_EXCLUSIVE",
                "host_clock_evidence(",
                "take_lock(context.engine",
                "await budget.claim(",
                "WATCHDOG_IDENTITY_REQUIRED",
                "endpoint = load_key(",
                "_quiet_transport_logs()",
            )
        ), launcher
        stream_command = stream_probe[stream_probe.index("async def run(argv") :]
        assert stream_command.index("LIVE_CALLS_NOT_CONFIRMED") < stream_command.index(
            "await run_live("
        )
    importers = [
        item for item in importers if item[0] not in {STREAM_PROBE_LAUNCHER, STREAM_PILOT_LAUNCHER}
    ]
    version_probe = VERSION_PROBE_LAUNCHER.read_text()
    version_tree = ast.parse(version_probe)
    for path, node in importers:
        if path == VERSION_PROBE_LAUNCHER:
            assert ast.dump(node) not in {ast.dump(item) for item in version_tree.body}
    live_run = version_probe[version_probe.index("async def run_live(") :]
    live_run = live_run[: live_run.index("\n# -- ")]
    version_checks = (
        "SIMULATION_HOOKS_ON_A_REAL_RUN",
        "code_version(environ)",
        "info = check_approval(",
        "NOT_EXCLUSIVE",
        "host_clock_evidence(",
        "take_lock(context.engine",
        "await budget.claim(",
        "WATCHDOG_IDENTITY_REQUIRED",
        "endpoint = load_key(",
        "_quiet_transport_logs()",
    )
    version_import = live_run.index("from src.solana.live import net")
    assert all(live_run.index(item) < version_import for item in version_checks)
    version_command = version_probe[version_probe.index("async def run(argv") :]
    assert version_command.index("LIVE_CALLS_NOT_CONFIRMED") < version_command.index(
        "await run_live("
    )
    importers = [item for item in importers if item[0] != VERSION_PROBE_LAUNCHER]
    probe = PROBE.read_text()
    probe_tree = ast.parse(probe)
    for path, node in importers:
        if path == PROBE:
            assert ast.dump(node) not in {ast.dump(item) for item in probe_tree.body}
    probe_series = probe[probe.index("async def series(") :]
    probe_series = probe_series[: probe_series.index("\ndef ")]
    probe_import = probe_series.index("from src.solana.live import net")
    assert all(
        probe_series.index(item) < probe_import
        for item in (
            "PROBE_AUTHORIZATIONS.get(",
            "--confirm-authorization",
            "report_directory(",
            "check_exclusive(",
            "claim_approval(",
        )
    )
    importers = [item for item in importers if item[0] != PROBE]
    calibration = CALIBRATION_LAUNCHER.read_text()
    calibration_tree = ast.parse(calibration)
    for path, node in importers:
        if path == CALIBRATION_LAUNCHER:
            assert ast.dump(node) not in {ast.dump(item) for item in calibration_tree.body}
    block = calibration[calibration.index("async def run_live_block(") :]
    block = block[: block.index("\nasync def ")]
    calibration_checks = (
        "SIMULATION_HOOKS_ON_A_REAL_RUN",
        "code_version(environ)",
        "info = check_approval(",
        "NOT_EXCLUSIVE",
        "take_lock(context.engine",
        "await block_allowed(",
        "await budget.claim(",
        "WATCHDOG_IDENTITY_REQUIRED",
        "endpoint = load_key(",
        "_quiet_transport_logs()",
    )
    import_at = block.index("from src.solana.live import net")
    assert all(block.index(item) < import_at for item in calibration_checks)
    command = calibration[calibration.index("async def run(argv") :]
    assert command.index("LIVE_CALLS_NOT_CONFIRMED") < command.index("await run_live_block(")
    importers = [item for item in importers if item[0] != CALIBRATION_LAUNCHER]
    pilot = PILOT_LAUNCHER.read_text()
    pilot_tree = ast.parse(pilot)
    for path, node in importers:
        if path == PILOT_LAUNCHER:
            assert ast.dump(node) not in {ast.dump(item) for item in pilot_tree.body}
    body = pilot[pilot.index("async def run_pilot(") :]
    body = body[: body.index("\nasync def ")]
    checks = (
        "SIMULATION_HOOKS_ON_A_REAL_RUN",
        "await _preflight(",
        "endpoint = load_key(",
        "_quiet_transport_logs()",
    )
    import_at = body.index("from src.solana.live import net")
    assert all(body.index(item) < import_at for item in checks)
    command = pilot[pilot.index("async def run(argv") :]
    assert command.index("LIVE_CALLS_NOT_CONFIRMED") < command.index("await run_pilot(")
    importers = [item for item in importers if item[0] != PILOT_LAUNCHER]
    source = (SOLANA / "live" / "run.py").read_text()
    module = ast.parse(source)
    top_level = {ast.dump(item) for item in module.body}
    for _, node in importers:
        assert ast.dump(node) not in top_level  # inside an approved branch
    for approval in ("approve_live(environ)", "approve_discovery(environ)"):
        branch = source.index(approval, source.index("async def command("))
        assert branch < source.index("from src.solana.live import net", branch)


def test_the_pilot_launcher_starts_only_ps_and_lsof():
    tree = ast.parse(PILOT_LAUNCHER.read_text())
    started = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ):
            assert node.func.attr == "run"
            argv = node.args[0]
            assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Name)
            started.append(argv.elts[0].id)
            assert not any(item.arg == "shell" for item in node.keywords)
    assert sorted(started) == ["lsof_binary", "ps_binary"]
    # Both come from fixed absolute paths, never from PATH.
    from src.solana.wallets import live

    assert all(item.startswith("/") and item.endswith("/ps") for item in live.PS_BINARIES)
    assert all(item.startswith("/") and item.endswith("/lsof") for item in live.LSOF_BINARIES)


def test_the_code_version_proof_starts_only_git_from_a_fixed_path():
    tree = ast.parse(CODE_VERSION.read_text())
    started = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ):
            assert node.func.attr == "run"
            argv = node.args[0]
            assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Name)
            started.append(argv.elts[0].id)
            assert not any(item.arg == "shell" for item in node.keywords)
    assert started == ["git_binary"]
    from src.solana.live import codeversion

    assert all(item.startswith("/") and item.endswith("/git") for item in codeversion.GIT_BINARIES)


def test_the_watchdog_starts_only_ps():
    tree = ast.parse(WATCHDOG.read_text())
    started = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"subprocess", "os"}
            and (
                node.func.value.id == "subprocess"
                or node.func.attr.startswith(("exec", "spawn", "system", "popen"))
            )
        ):
            assert (node.func.value.id, node.func.attr) == ("subprocess", "run")
            argv = node.args[0]
            assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Name)
            started.append(argv.elts[0].id)
            assert not any(item.arg == "shell" for item in node.keywords)
    assert started == ["ps_binary"]
    from src.solana.live import watchdog

    assert all(item.startswith("/") and item.endswith("/ps") for item in watchdog.PS_BINARIES)


def _started(path: Path) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and (
            node.func.value.id == "subprocess"
            or (
                node.func.value.id == "os"
                and node.func.attr.startswith(("exec", "spawn", "system", "popen", "fork", "kill"))
            )
        )
    ]


def test_the_monitor_starts_only_ps_and_the_approved_command():
    calls = _started(MONITOR_COLLECT)
    assert len(calls) == 2
    for call in calls:
        argv = call.args[0]
        assert isinstance(argv, ast.List) and isinstance(argv.elts[0], ast.Constant)
        assert argv.elts[0].value == "/bin/ps"
    # The way out for a message: one place, the approved argument list, no shell
    # and none of this process's settings.
    (command,) = _started(MONITOR_RUN)
    assert ast.unparse(command.args[0]) == "self.argv"
    assert "env" in {item.arg for item in command.keywords}
    for call in (*calls, command):
        assert ast.unparse(call.func) == "subprocess.run"
        assert not any(item.arg == "shell" for item in call.keywords)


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
