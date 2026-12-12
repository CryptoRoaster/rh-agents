# ruff: noqa: E501  (a content table: German cockpit texts are kept on one line each)
"""The authoritative registry of the ten agent roles.

One place says what each role is responsible for, which capabilities it has
(with the module that implements each), what it depends on, which evidence it
needs and produces, and how it is operated. The cockpit reads this through
`/api/agents` instead of keeping its own copy, and `ARCHITECTURE.md`'s component
table is checked against it (tests/agents/test_registry.py).

The *state* of a role is never written here by hand. `role_state` derives it
at read time from separate facts, kept apart on purpose:

- implementation: every capability module named here is importable;
- offline validation: a verified offline replay run on real recorded data in
  which the role's capability produced findings (`src.offline`);
- unit tests: the named test packages exist (interface tests with recorded or
  fake model answers are labelled `INTERFACE_TEST_DOUBLE` and never count as
  validation of model judgement);
- activation: every worker flag defaults to false;
- runtime: this registry has no telemetry channel to any worker, so the state
  is `NO_RUNTIME_EVIDENCE`, never "running" by assumption.

Readiness is therefore never inferred from the existence of code.
"""

import importlib.util
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.core.models import Contract
from src.orchestration.workflow.models import EvidenceType
from src.orchestration.workflow.policy import CURRENT_WORKFLOW

BACKEND: Final = Path(__file__).resolve().parents[2]

Kind = Literal["COORDINATOR", "SPECIALIST", "SAFETY_SERVICE", "RECORD_SERVICE", "SYNTHESIS"]
Engine = Literal["MODEL", "DETERMINISTIC", "DETERMINISTIC_PLUS_MODEL"]
Scope = Literal["EVM_RUNTIME", "SOLANA_OFFLINE", "SHARED"]
ModelUse = Literal["NONE", "REQUIRED", "OPTIONAL_COMMENTARY", "NOT_RUN_OFFLINE"]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Capability(Frozen):
    id: str
    title: str
    module: str  # dotted import path
    scope: Scope
    model: ModelUse


class SolanaRelation(Frozen):
    kind: Literal["OFFLINE_CAPABILITY", "FUTURE_SCOPE", "BUDGET_SHARE", "BOUNDARY"]
    text: str
    href: str | None = None
    link_label: str | None = None
    source: str


class Operation(Frozen):
    flags: tuple[str, ...]
    requires: str
    real_data: str


class AgentDefinition(Frozen):
    name: str
    kind: Kind
    role: str
    summary: str
    engine: Engine
    evidence_type: EvidenceType | None = None
    depends_on: tuple[str, ...] = ()
    feeds: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    capabilities: tuple[Capability, ...] = Field(min_length=1)
    tests: tuple[str, ...] = ()
    interface_test_doubles: tuple[str, ...] = ()
    operation: Operation
    gaps: tuple[str, ...] = ()
    solana: tuple[SolanaRelation, ...] = ()
    # The text ARCHITECTURE.md's component table shows for this role.
    architecture: str


def _cap(
    id: str, title: str, module: str, scope: Scope = "EVM_RUNTIME", model: ModelUse = "NONE"
) -> Capability:
    return Capability(id=id, title=title, module=module, scope=scope, model=model)


OFFLINE_LINK: Final = "/agents#offline"

AGENTS: Final[tuple[AgentDefinition, ...]] = (
    AgentDefinition(
        name="COMMANDER",
        kind="COORDINATOR",
        role="Orchestrierung und Lebenszyklus der Trade-Cases",
        summary=(
            "Öffnet Trade-Cases über deterministische Aufnahme-Gates, liest den Case über eine "
            "gemeinsame Kontext-Montage und entscheidet koordinierend; kann weder Evidenz noch "
            "Risiko überstimmen."
        ),
        engine="DETERMINISTIC",
        depends_on=("ORBIT", "ATLAS", "SIGNAL", "VECTOR", "PULSE", "ANCHOR", "FUSE"),
        feeds=("SENTINEL",),
        needs=("Case-Status", "aktuelle Evidenz je Typ", "Systemsteuerung (Kill-Switch, Modus)"),
        produces=("trade_cases", "Koordinationsentscheidung mit Kontext-Digest"),
        capabilities=(
            _cap(
                "commander.intake-gates",
                "Reine Aufnahme-Gates (Chain, Fixture, Alter)",
                "src.orchestration.commander.intake",
                "SHARED",
            ),
            _cap(
                "commander.context",
                "Kontext-Montage ohne I/O (Runtime und Offline identisch)",
                "src.orchestration.commander.context",
                "SHARED",
            ),
            _cap(
                "commander.decide",
                "Koordinationsentscheidung (Pause, Halt, Warten, Risiko)",
                "src.orchestration.commander.decision",
                "SHARED",
            ),
            _cap(
                "commander.offline-replay",
                "Offline-Fallprozess über aufgezeichnete Solana-Daten",
                "src.offline.pipeline",
                "SOLANA_OFFLINE",
            ),
        ),
        tests=("tests/commander", "tests/offline"),
        operation=Operation(
            flags=("PAPER_RUNNER_ENABLED=false", "Runner nur mit --once"),
            requires="kein Modell",
            real_data="Offline-Replay auf LIVE02/LIVE03; kein Lauf im Live-Betrieb.",
        ),
        gaps=(
            "Live-Aufnahmepolicy kennt Solana nicht (CHAIN_NOT_ENABLED); Offline-Policy nur im Replay",
            "Kein Sizing-Input: Entscheidung endet vor SENTINEL mit AUTONOMOUS_SIZING_INPUT_MISSING",
            "Flags commander_worker_enabled / commander_intake_enabled werden im Code nicht gelesen",
        ),
        architecture="Deterministic coordinator; pure intake gates and context assembly; offline replay",
    ),
    AgentDefinition(
        name="SENTINEL",
        kind="SAFETY_SERVICE",
        role="Unbedingte harte Risikogrenzen",
        summary=(
            "Deterministische Risiko-Engine ohne LLM. Jede Anfrage passiert sie; ist eine Anfrage "
            "unvollständig, lehnt die Admission mit den Codes der Engine ab, statt sie zu umgehen."
        ),
        engine="DETERMINISTIC",
        depends_on=("ATLAS", "VECTOR", "PULSE", "ANCHOR", "LEDGER"),
        feeds=("COMMANDER",),
        needs=(
            "Marktsnapshot in USD",
            "Holder- und Token-Sicherheit",
            "Portfoliofakten",
            "Grenzwerte",
        ),
        produces=("risk_decisions", "Admission mit Begründungscodes"),
        capabilities=(
            _cap(
                "sentinel.engine",
                "Risiko-Engine (Kill-Switch, Modus, Frische, Holder, Liquidität, FDV, Slippage, Portfolio)",
                "src.risk.engine",
                "SHARED",
            ),
            _cap(
                "sentinel.authorization",
                "Autorisierung APPROVED / LIMITED / REJECTED",
                "src.risk.authorization",
                "SHARED",
            ),
            _cap(
                "sentinel.admission",
                "Admission: Engine-Aufruf oder fail-closed Ablehnung mit Engine-Codes",
                "src.risk.admission",
                "SHARED",
            ),
            _cap(
                "sentinel.analytical-request",
                "Vollständige analytische Risikoanfrage je Fall (nie ausführbar, kein TradeIntent)",
                "src.offline.analytical_request",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "sentinel.exit-block-diagnosis",
                "Issue #114: SELL-Block-Klassen und Eskalation (nur Diagnose, Policy unverändert)",
                "src.risk.exitblock",
                "SHARED",
            ),
        ),
        tests=("tests/test_risk.py", "tests/test_risk_authorization.py", "tests/offline"),
        operation=Operation(
            flags=("immer aktiv in jedem PAPER-Pfad", "offline in jedem Replay-Fall"),
            requires="kein Modell",
            real_data="Hat nie einen echten Kauf freigegeben; im Replay jede Entscheidung abgelehnt.",
        ),
        gaps=(
            "Issue #114 offen: SELL bei unbekannter Holder-Domäne (nur gekennzeichnet, unverändert)",
        ),
        solana=(
            SolanaRelation(
                kind="BOUNDARY",
                text="Für Solana existiert kein USD-Marktsnapshot und keine Quote: die Admission lehnt mit MARKET_SNAPSHOT_UNAVAILABLE ab. Solana-Scores sind nie eine SENTINEL-Eingabe.",
                href=OFFLINE_LINK,
                link_label="Offline-Entscheidungen ansehen",
                source="backend/src/risk/admission.py",
            ),
        ),
        architecture="Deterministic Python service; admission gate for incomplete requests",
    ),
    AgentDefinition(
        name="ORBIT",
        kind="SPECIALIST",
        role="Marktchancen entdecken",
        summary=(
            "Liefert DISCOVERY-Evidenz, nie Kauf, Größe oder Route. Offline klassifiziert ORBIT "
            "anhand des aufgezeichneten Observer-Scores und der Erstellungsbelege, ohne Modell."
        ),
        engine="MODEL",
        evidence_type=EvidenceType.DISCOVERY,
        feeds=("FUSE", "COMMANDER"),
        needs=("Erstellungs-Claim", "Finalität", "Observer-Score mit Coverage"),
        produces=("DISCOVERY_EVIDENCE",),
        capabilities=(
            _cap(
                "orbit.worker",
                "Modellgestützter Worker mit semantischer Validierung",
                "src.agents.orbit.handler",
                "EVM_RUNTIME",
                "REQUIRED",
            ),
            _cap(
                "orbit.scout",
                "Watch-Reviews im Early-Discovery-Scout",
                "src.scout.service",
                "EVM_RUNTIME",
                "REQUIRED",
            ),
            _cap(
                "orbit.solana-offline",
                "Kandidatenbewertung aus Score und Claim, punktgenau",
                "src.agents.orbit.offline",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
            _cap(
                "orbit.trade-flow",
                "Handelsfluss punktgenau: Trades (bestätigt/Provider) oder Netto-Zufluss aus Kurvenreserven",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "orbit.model-interface",
                "Modell-Schnittstelle: strukturierte Ein-/Ausgabe, Evidenzbezug, Identität, Kosten- und Zeitgrenzen (nur Aufzeichnung/Testdouble)",
                "src.offline.modeladapter",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
        ),
        tests=("tests/orbit", "tests/offline"),
        interface_test_doubles=("tests/orbit (aufgezeichnete/Fake-Modellantworten)",),
        operation=Operation(
            flags=("ORBIT_WORKER_ENABLED=false", "REASONING_PROVIDER=disabled"),
            requires="LLM erforderlich (offline: kein Modell)",
            real_data="Offline-Replay auf LIVE02/LIVE03; Observer-Score ohne Trades meist UNSCORED.",
        ),
        gaps=(
            "Evaluationskampagne v2 nicht gelaufen",
            "Modellbudget nicht freigegeben",
            "Solana-Score ohne Trades unvollständig (SPEED/WHALES/PULSE unbekannt)",
            "Keine Trades erfasst: Fluss nur aus Kurvenreserven abgeleitet (Schema v4 vorbereitet, nicht angewendet)",
        ),
        solana=(
            SolanaRelation(
                kind="OFFLINE_CAPABILITY",
                text="Bewertet jeden aufgezeichneten Launch zum Entscheidungszeitpunkt.",
                href=OFFLINE_LINK,
                link_label="Offline-Befunde",
                source="backend/src/agents/orbit/offline.py",
            ),
        ),
        architecture="Model-backed worker, disabled by default; deterministic Solana offline assessment",
    ),
    AgentDefinition(
        name="ATLAS",
        kind="SPECIALIST",
        role="On-Chain-, Holder- und Wallet-Analyse",
        summary=(
            "Fakten zuerst, dann ein versioniertes Policy-Urteil CLEAR, BLOCKED oder "
            "INSUFFICIENT_DATA. Offline: Mint-Authorities, Holder-Lesung und Creator-Funding "
            "aus Solana-Beobachtungen, punktgenau."
        ),
        engine="DETERMINISTIC_PLUS_MODEL",
        evidence_type=EvidenceType.ONCHAIN,
        feeds=("FUSE", "SENTINEL", "COMMANDER"),
        needs=(
            "Mint-Lesung",
            "Holder-Lesung",
            "Creator-Rollen und Funding-Kanten (Wallet Intelligence)",
        ),
        produces=("ONCHAIN_EVIDENCE",),
        capabilities=(
            _cap("atlas.policy", "Policy atlas-policy-v2", "src.agents.atlas.policy"),
            _cap(
                "atlas.worker",
                "EVM-Worker mit Holder- und Creator-Quellen",
                "src.agents.atlas.handler",
                "EVM_RUNTIME",
                "OPTIONAL_COMMENTARY",
            ),
            _cap(
                "atlas.v4-census",
                "Uniswap-V4-Pool-Zensus und Positionskontrolle",
                "src.agents.atlas.v4.census",
            ),
            _cap(
                "atlas.funding-graph",
                "Creator-Funding-Graph (EVM)",
                "src.agents.atlas.funding.graph",
            ),
            _cap(
                "atlas.solana-offline",
                "Solana-Integrität: Vertrag, Holder, Creator-Signale",
                "src.agents.atlas.offline",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "atlas.holder-series",
                "Holder-Konzentration bei Erkennung und Verlauf (größte Konten)",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "atlas.creator-links",
                "Direkte und indirekte Funder (belegt), Hypothesen getrennt, Abdeckung ausgewiesen",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
        ),
        tests=("tests/atlas", "tests/offline"),
        interface_test_doubles=("tests/atlas (Fake-Kommentar-Modell)",),
        operation=Operation(
            flags=(
                "ATLAS_WORKER_ENABLED=false",
                "ATLAS_V4_POOL_CONTROL_ENABLED=false",
                "ATLAS_FUNDING_GRAPH_ENABLED=false",
            ),
            requires="Modell optional",
            real_data="Offline-Replay auf LIVE02/LIVE03 und Wallet Intelligence; Holder-Lesungen nur für wenige Launches.",
        ),
        gaps=(
            "Holder-Lesung erst nach ~5 min: bei +60 s immer INSUFFICIENT; Folgelesungen ab 20 s vorgeschlagen (deaktiviert)",
            "Creator-Historien nur HISTORY_PARTIAL; keine vollständige Wallet-Analyse",
            "V2/V3-LP-Kontrolle offen (#102)",
        ),
        solana=(
            SolanaRelation(
                kind="OFFLINE_CAPABILITY",
                text="Liest Mint-, Holder- und Wallet-Evidenz nur bis zum Entscheidungszeitpunkt.",
                href=OFFLINE_LINK,
                link_label="Offline-Befunde",
                source="backend/src/agents/atlas/offline.py",
            ),
            SolanaRelation(
                kind="BUDGET_SHARE",
                text="Das Solana-Provider-Budget hält für ATLAS einen Tagesanteil von 1.000 Credits vor; offline wird nichts verbraucht.",
                href="/solana/system",
                link_label="System & Budget ansehen",
                source="docs/solana-wallet-graph.md",
            ),
        ),
        architecture="Deterministic verdict, optional model commentary; Solana offline integrity",
    ),
    AgentDefinition(
        name="SIGNAL",
        kind="SPECIALIST",
        role="Stimmung, soziale Aktivität, Hype gegenüber Nachfrage",
        summary=(
            "Sechs getrennte Achsen statt eines Scores. Offline gibt es weder soziale Daten noch "
            "beobachtete Trades; SIGNAL meldet beides ausdrücklich als fehlend."
        ),
        engine="DETERMINISTIC_PLUS_MODEL",
        evidence_type=EvidenceType.SENTIMENT,
        feeds=("FUSE",),
        needs=("soziale Beobachtungen", "On-Chain-Handelsfluss"),
        produces=("SENTIMENT_EVIDENCE",),
        capabilities=(
            _cap(
                "signal.quality", "Qualitäts- und Manipulationsschicht", "src.agents.signal.quality"
            ),
            _cap(
                "signal.neynar",
                "Neynar/Farcaster-Adapter",
                "src.agents.signal.sources.neynar",
                "EVM_RUNTIME",
                "REQUIRED",
            ),
            _cap(
                "signal.solana-offline",
                "Explizite Fehlanzeige sozialer und Fluss-Evidenz",
                "src.agents.signal.offline",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
            _cap(
                "signal.onchain-flow",
                "On-Chain-Fluss aus Trades oder Kurvenreserven (keine Stimmung)",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "signal.model-interface",
                "Modell-Schnittstelle: strukturierte Ein-/Ausgabe, Evidenzbezug, Identität, Kosten- und Zeitgrenzen (nur Aufzeichnung/Testdouble)",
                "src.offline.modeladapter",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
        ),
        tests=("tests/signal", "tests/offline"),
        interface_test_doubles=(
            "src/agents/signal/fake.py (Fake-Quelle, nur Schnittstellentests)",
        ),
        operation=Operation(
            flags=("SIGNAL_WORKER_ENABLED=false", "SIGNAL_SOCIAL_PROVIDER=disabled"),
            requires="LLM und Neynar-Schlüssel erforderlich",
            real_data="Offline: keine sozialen Daten erhoben, keine Trades beobachtet.",
        ),
        gaps=("Keine Solana-Sozialquelle", "solana_trades leer: kein Handelsfluss"),
        architecture="Deterministic quality layer plus model reading, disabled by default",
    ),
    AgentDefinition(
        name="VECTOR",
        kind="SPECIALIST",
        role="Einstieg, Invalidierung, Ziele",
        summary=(
            "Schlägt Setups nur nach bestandenem Datenlage-Gate vor. Offline prüft VECTOR das Gate "
            "auf den Kurvenlesungen: zu kurz und falsche Preisbasis, daher kein Setup."
        ),
        engine="MODEL",
        evidence_type=EvidenceType.TRADE_SETUP,
        depends_on=("ORBIT",),
        feeds=("PULSE", "ANCHOR", "SENTINEL", "FUSE"),
        needs=("Markthistorie in USD je Basiseinheit, 24 geschlossene Stundenbalken",),
        produces=("TRADE_SETUP_EVIDENCE",),
        capabilities=(
            _cap(
                "vector.worker",
                "Setup-Worker mit Prompt, Validierung und Policy",
                "src.agents.vector.handler",
                "EVM_RUNTIME",
                "REQUIRED",
            ),
            _cap(
                "vector.sufficiency",
                "Deterministisches Datenlage-Gate vor dem Modell",
                "src.agents.vector.sufficiency",
                "SHARED",
            ),
            _cap(
                "vector.solana-offline",
                "Gate-Prüfung auf Solana-Kurvenlesungen",
                "src.agents.vector.offline",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
            _cap(
                "vector.price-path",
                "Preispfad aus Kurvenlesungen: Veränderung, Drawdown, Beschleunigung",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "vector.model-interface",
                "Modell-Schnittstelle: strukturierte Ein-/Ausgabe, Evidenzbezug, Identität, Kosten- und Zeitgrenzen (nur Aufzeichnung/Testdouble)",
                "src.offline.modeladapter",
                "SOLANA_OFFLINE",
                "NOT_RUN_OFFLINE",
            ),
        ),
        tests=("tests/vector", "tests/offline"),
        interface_test_doubles=("tests/vector (Fake-Modellantworten)",),
        operation=Operation(
            flags=("VECTOR_WORKER_ENABLED=false", "VECTOR_HISTORY_PROVIDER=disabled"),
            requires="LLM erforderlich",
            real_data="Offline: Gate auf allen Fällen geschlossen (Preisbasis SOL, Historie Minuten statt Stunden).",
        ),
        gaps=(
            "Keine USD-Preisbasis für Solana",
            "Nur Long-Setups",
            "Preispfad aus 1–5 Kurvenlesungen: keine Stundenbalken",
        ),
        architecture="Model-backed worker behind a deterministic sufficiency gate, disabled by default",
    ),
    AgentDefinition(
        name="PULSE",
        kind="SPECIALIST",
        role="Einstiegs-Trigger",
        summary=(
            "Deterministischer Trigger-Monitor über Beobachtungsfenster. Offline prüft PULSE "
            "Frische und Fenster auf den aufgezeichneten Spuren und feuert ohne Setup nie."
        ),
        engine="DETERMINISTIC",
        evidence_type=EvidenceType.TRIGGER,
        depends_on=("VECTOR",),
        feeds=("ANCHOR",),
        needs=("aktuelles Setup", "frische Marktbeobachtungen"),
        produces=("TRIGGER_EVIDENCE",),
        capabilities=(
            _cap(
                "pulse.evaluator",
                "PRICE_GTE, PRICE_LTE und Bereich über ein Fenster",
                "src.agents.pulse.evaluator",
                "SHARED",
            ),
            _cap(
                "pulse.solana-offline",
                "Fenster- und Frischeprüfung auf Kurvenlesungen",
                "src.agents.pulse.offline",
                "SOLANA_OFFLINE",
            ),
        ),
        tests=("tests/pulse", "tests/offline"),
        operation=Operation(
            flags=("PULSE_WORKER_ENABLED=false",),
            requires="kein Modell",
            real_data="Offline-Replay: kein Setup vorhanden, kein Trigger.",
        ),
        gaps=("Keine Tick-genaue Beobachtung",),
        architecture="Deterministic trigger monitor, no model, disabled by default",
    ),
    AgentDefinition(
        name="ANCHOR",
        kind="SPECIALIST",
        role="Liquidität, Routen, Preiswirkung, Slippage",
        summary=(
            "Ausführungsliquidität aus Quotes. Für Solana gibt es keine Quote-Quelle: ANCHOR meldet "
            "die gemessene Kurvenreserve als Fakt und Quote, Slippage und Größe als unbekannt."
        ),
        engine="DETERMINISTIC",
        evidence_type=EvidenceType.LIQUIDITY_EXECUTION,
        depends_on=("VECTOR", "PULSE"),
        feeds=("SENTINEL",),
        needs=("ausführbare Quotes", "Trigger"),
        produces=("LIQUIDITY_EXECUTION_EVIDENCE",),
        capabilities=(
            _cap(
                "anchor.assessment",
                "Quote-Leiter und Kapazität BOUNDED/AT_LEAST/NONE/UNKNOWN",
                "src.agents.anchor.assessment",
            ),
            _cap(
                "anchor.solana-offline",
                "Kurvenreserve als Fakt, keine simulierte Quote",
                "src.agents.anchor.offline",
                "SOLANA_OFFLINE",
            ),
            _cap(
                "anchor.size-check",
                "Analytische Größenprüfung auf der Kurve (Modell, keine Quote, keine Größe)",
                "src.offline.evidence",
                "SOLANA_OFFLINE",
            ),
        ),
        tests=("tests/anchor", "tests/offline"),
        operation=Operation(
            flags=("ANCHOR_WORKER_ENABLED=false", "EXECUTION_QUOTE_PROVIDER=disabled"),
            requires="kein Modell",
            real_data="Offline: im Workflow nie erreicht (kein Trigger).",
        ),
        gaps=("Keine Solana-Quote-Quelle", "Kein USD-Wert der Kurvenreserve"),
        architecture="Deterministic liquidity assessment, disabled by default",
    ),
    AgentDefinition(
        name="FUSE",
        kind="SYNTHESIS",
        role="Validierte Evidenz zusammenführen",
        summary=(
            "Beratende Synthese: Lücken, Blocker und Vorsichtsfaktoren mit Herkunft, Frische und "
            "Grenzen, ohne Score oder Gewichte. Offline läuft der echte Synthesizer."
        ),
        engine="DETERMINISTIC",
        evidence_type=EvidenceType.SYNTHESIS,
        depends_on=("ORBIT", "ATLAS", "SIGNAL", "VECTOR"),
        feeds=("COMMANDER",),
        needs=("aktuelle Evidenz von ORBIT, ATLAS, SIGNAL, VECTOR",),
        produces=("SYNTHESIS_EVIDENCE",),
        capabilities=(
            _cap(
                "fuse.synthesis",
                "Deterministischer Synthesizer",
                "src.agents.fuse.synthesis",
                "SHARED",
            ),
            _cap(
                "fuse.context",
                "Quellen- und Lückenaufbau ohne I/O",
                "src.agents.fuse.context",
                "SHARED",
            ),
            _cap(
                "fuse.consistency",
                "Agentenübergreifende Konsistenz und Look-ahead-Sperre",
                "src.offline.consistency",
                "SOLANA_OFFLINE",
            ),
        ),
        tests=("tests/fuse", "tests/offline"),
        operation=Operation(
            flags=("FUSE_WORKER_ENABLED=false",),
            requires="kein Modell",
            real_data="Offline-Replay auf LIVE02/LIVE03.",
        ),
        gaps=("COMMANDER liest die Synthese nur beratend",),
        architecture="Deterministic advisory synthesis, disabled by default",
    ),
    AgentDefinition(
        name="LEDGER",
        kind="RECORD_SERVICE",
        role="Fills, Positionen, PnL und Entscheidungsprotokoll",
        summary=(
            "Deterministische Buchhaltung, maßgeblich für Positionen. Neu: ein hashverkettetes, "
            "nur anhängendes Protokoll der Offline-Entscheidungen, ohne Fills oder Ergebnisse."
        ),
        engine="DETERMINISTIC",
        depends_on=("COMMANDER", "SENTINEL"),
        needs=("Entscheidungen", "(Paper) Fills"),
        produces=("paper_accounts", "positions", "Entscheidungsprotokoll (JSONL, Hash-Kette)"),
        capabilities=(
            _cap("ledger.accounting", "apply_fill, gewichteter Einstand", "src.ledger.accounting"),
            _cap("ledger.portfolio", "Portfoliofakten für SENTINEL", "src.ledger.portfolio"),
            _cap(
                "ledger.decisions",
                "Hashverkettetes Entscheidungsprotokoll mit Prüfung",
                "src.ledger.decisions",
                "SHARED",
            ),
        ),
        tests=("tests/test_ledger.py", "tests/offline"),
        operation=Operation(
            flags=("immer Teil des PAPER-Pfads", "Protokoll in jedem Replay"),
            requires="kein Modell",
            real_data="Keine echten Fills; Offline-Protokolle verifiziert.",
        ),
        gaps=("Abgleich (Reconciliation) geplant",),
        architecture="Deterministic accounting; hash-chained offline decision protocol",
    ),
)

TEN: Final = (
    "COMMANDER",
    "SENTINEL",
    "ORBIT",
    "VECTOR",
    "PULSE",
    "SIGNAL",
    "ATLAS",
    "ANCHOR",
    "FUSE",
    "LEDGER",
)
AUXILIARY: Final = {
    "EARLY": "deterministischer Setup-Erzeuger für junge Pools (trade-case-early-v1), ersetzt dort VECTOR; keine der zehn Rollen"
}


def definition(name: str) -> AgentDefinition | None:
    return next((item for item in AGENTS if item.name == name), None)


def workflow_slot(item: AgentDefinition) -> dict[str, Any] | None:
    """Where the current workflow places this role, read from the policy itself."""
    if item.evidence_type is None:
        return None
    requirement = next(
        (
            entry
            for entry in CURRENT_WORKFLOW.requirements
            if entry.evidence_type == item.evidence_type
        ),
        None,
    )
    if requirement is None:
        return None
    return {
        "workflow": CURRENT_WORKFLOW.version,
        "evidence_type": item.evidence_type.value,
        "required": requirement.required,
        "safety_critical": requirement.safety_critical,
    }


def implemented(item: AgentDefinition) -> dict[str, bool]:
    return {cap.id: importlib.util.find_spec(cap.module) is not None for cap in item.capabilities}


def _validated(name: str, run: dict[str, Any] | None) -> dict[str, Any]:
    if run is None:
        return {"state": "NOT_VALIDATED", "basis": "Kein verifizierter Offline-Lauf vorhanden."}
    summary = run.get("summary") or {}
    verdicts = (summary.get("agent_verdicts") or {}).get(name)
    evidence: dict[str, Any] | None = None
    if verdicts:
        evidence = {"verdicts": verdicts, "gaps": (summary.get("agent_gaps") or {}).get(name, {})}
    elif name == "COMMANDER" and summary.get("commander"):
        evidence = {"decisions": summary["commander"], "intake": summary.get("intake", {})}
    elif name == "SENTINEL" and summary.get("sentinel_reasons"):
        evidence = {"reasons": summary["sentinel_reasons"]}
    elif name == "LEDGER" and run.get("integrity", {}).get("verified"):
        evidence = {
            "decisions": run["integrity"].get("decisions"),
            "head": run["integrity"].get("head"),
        }
    if evidence is None:
        return {"state": "NOT_VALIDATED", "basis": "Rolle im Offline-Lauf ohne Befund."}
    return {
        "state": "OFFLINE_VALIDATED_REAL_DATA",
        "run_id": run.get("run_id"),
        "decisions": (run.get("counts") or {}).get("decisions"),
        "knowledge_mode": (run.get("config") or {}).get("knowledge_mode"),
        "evidence": evidence,
        "basis": "Verifizierter Offline-Replay auf aufgezeichneten Beobachtungen (keine Live-Aktivität).",
    }


def role_state(item: AgentDefinition, run: dict[str, Any] | None) -> dict[str, Any]:
    modules = implemented(item)
    tests = {path: (BACKEND / path).exists() for path in item.tests}
    return {
        "implementation": {
            "state": "IMPLEMENTED" if all(modules.values()) else "INCOMPLETE",
            "capabilities": modules,
        },
        "offline_validation": _validated(item.name, run),
        "tests": {
            "state": "PRESENT" if tests and all(tests.values()) else "MISSING",
            "paths": tests,
        },
        "interface_test_doubles": {
            "state": "INTERFACE_TEST_DOUBLE" if item.interface_test_doubles else "NONE",
            "paths": list(item.interface_test_doubles),
            "note": "Nur Schnittstellenprüfung; kein Nachweis von Modellurteil.",
        },
        "activation": {
            "state": "DISABLED_BY_DEFAULT",
            "flags": list(item.operation.flags),
        },
        "runtime": {
            "state": "NO_RUNTIME_EVIDENCE",
            "basis": "Kein Telemetriekanal zu Agenten-Workern; das Cockpit startet keine Agenten.",
        },
    }


def public(item: AgentDefinition, run: dict[str, Any] | None) -> dict[str, Any]:
    data = item.model_dump(mode="json")
    data["workflow"] = workflow_slot(item)
    data["state"] = role_state(item, run)
    return data


class Component(Contract):
    """The `/api/system` component list (kept for its existing consumers)."""

    name: str
    role: str
    kind: Literal["agent", "deterministic_service", "infrastructure"]
    status: Literal["IMPLEMENTED", "PAPER_READY"]


COMPONENTS = (
    *(
        Component(
            name=item.name,
            role=item.role,
            kind="deterministic_service"
            if item.kind in {"SAFETY_SERVICE", "RECORD_SERVICE"}
            else "agent",
            status="PAPER_READY"
            if item.kind in {"SAFETY_SERVICE", "RECORD_SERVICE"}
            else "IMPLEMENTED",
        )
        for item in AGENTS
    ),
    Component(
        name="EXECUTOR", role="Paper fill simulation", kind="infrastructure", status="PAPER_READY"
    ),
)
