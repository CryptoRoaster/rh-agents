// What each of the ten roles really is in the code base: built capabilities,
// evidence, interfaces, the default operating state and what is still missing.
// This is a documented build state taken from ARCHITECTURE.md, docs/ and
// backend/src at the commit named below. It is NOT runtime telemetry: no value
// here is read from a running agent, and no agent runs autonomously on this
// code base by default (every worker flag defaults to false, TRADING_MODE is
// OBSERVE). Demo metrics live in console-data.ts and stay labelled as demo.
import type { AgentName } from "./console-data";

export const AGENT_STATUS_BASIS = {
  commit: "781cb41",
  sources: "ARCHITECTURE.md, docs/technical-handover.md, backend/src",
  note: "Entwicklungsstand aus Code und Dokumentation. Keine Laufzeit-Telemetrie: Das Cockpit liest keinen Agentenzustand.",
} as const;

// Build stage of the role, independent of whether it runs.
export type BuildStage =
  | "BUILT_DISABLED" // implemented worker, off by default
  | "BUILT_RUNNER" // implemented, runs only inside a one-shot paper runner pass
  | "SERVICE"; // deterministic service, part of every PAPER path

export const STAGE_LABEL: Record<BuildStage, string> = {
  BUILT_DISABLED: "Implementiert · standardmäßig aus",
  BUILT_RUNNER: "Implementiert · nur im Paper-Runner",
  SERVICE: "Deterministischer Dienst · im Paper-Pfad",
};

export type Engine = "MODEL" | "DETERMINISTIC" | "DETERMINISTIC_PLUS_MODEL";

export const ENGINE_LABEL: Record<Engine, string> = {
  MODEL: "Modellgestützt (LLM nötig)",
  DETERMINISTIC: "Deterministisch, kein Modell",
  DETERMINISTIC_PLUS_MODEL:
    "Deterministisches Urteil, Modell nur für Kommentar (optional)",
};

// How a Solana Intelligence area relates to a role. Only documented relations
// are listed; a role without one says so instead of being forced into one.
export interface SolanaRelation {
  kind: "FUTURE_SCOPE" | "BUDGET_SHARE" | "BOUNDARY";
  text: string;
  href?: string;
  linkLabel?: string;
  source: string;
}

export interface AgentStatus {
  name: AgentName;
  role: string;
  stage: BuildStage;
  engine: Engine;
  summary: string;
  built: { text: string; path: string }[];
  evidence: string[];
  interfaces: string[];
  operation: { flags: string[]; requires: string; realData: string };
  missing: string[];
  solana: SolanaRelation[];
}

export const AGENT_STATUS: AgentStatus[] = [
  {
    name: "COMMANDER",
    role: "Orchestrierung und Lebenszyklus der Trade-Cases",
    stage: "BUILT_RUNNER",
    engine: "DETERMINISTIC",
    summary:
      "Lesende Steuerungsebene mit autonomer Case-Aufnahme. Läuft nur in einem einmaligen Paper-Runner-Durchlauf.",
    built: [
      {
        text: "Entscheidungs- und Policy-Ebene (nur Lease und Kontext)",
        path: "backend/src/orchestration/commander/decision.py",
      },
      {
        text: "Autonome, idempotente Case-Aufnahme (älteste zuerst)",
        path: "backend/src/orchestration/commander/intake.py",
      },
      {
        text: "Kill-Switch COMMANDER_KILL_SWITCH",
        path: "backend/src/orchestration/commander/policy.py",
      },
    ],
    evidence: ["liest Case-Status und Evidenz", "öffnet trade_cases"],
    interfaces: [
      "alle Spezialisten über den Workflow-Zustand",
      "Risiko-Anfrage und Paper-Fill über den Runner",
    ],
    operation: {
      flags: ["PAPER_RUNNER_ENABLED=false", "Runner nur mit --once"],
      requires: "kein Modell",
      realData: "Kein Nachweis eines Laufs auf echten Daten.",
    },
    missing: [
      "Kein eigener COMMANDER-Worker pro Case",
      "Flags commander_worker_enabled / commander_intake_enabled werden im Code nicht gelesen",
    ],
    solana: [],
  },
  {
    name: "SENTINEL",
    role: "Unbedingte harte Risikogrenzen",
    stage: "SERVICE",
    engine: "DETERMINISTIC",
    summary:
      "Deterministische Risiko-Engine ohne LLM. Jede Handelsabsicht muss sie passieren; ein Agent kann eine Ablehnung nicht aufheben.",
    built: [
      { text: "Risiko-Engine", path: "backend/src/risk/engine.py" },
      {
        text: "Autorisierung APPROVED / LIMITED / REJECTED",
        path: "backend/src/risk/authorization.py",
      },
      {
        text: "Grenzen u. a. Top-10-Holder ≤ 35 %, Liquidität/FDV, LP-Kontrolle, 30 s Frische, Tagesverlust, Kill-Switch",
        path: "backend/src/risk/engine.py",
      },
    ],
    evidence: [
      "risk_decisions",
      "trade_case_risk_bindings",
      "trade_case_risk_requests",
    ],
    interfaces: [
      "Evidenz von ATLAS, VECTOR/EARLY, PULSE, ANCHOR",
      "Portfolio aus LEDGER",
    ],
    operation: {
      flags: ["immer aktiv in jedem PAPER-Pfad"],
      requires: "kein Modell",
      realData:
        "Hat nie einen echten Kauf freigegeben (kein PAPER-BUY, kein LIVE-Trade).",
    },
    missing: [
      "Issue #114 vor LIVE: SELL-blockierende Codes bei UNKNOWN-Daten trennen",
    ],
    solana: [
      {
        kind: "BOUNDARY",
        text: "Solana ist ausgeschlossen: Ein Solana-Kauf würde mit LP_CONTROL_UNKNOWN abgelehnt. Solana-Scores und Rug-Hinweise sind nie eine SENTINEL-Eingabe.",
        source: "docs/solana-discovery-stage-01.md",
      },
    ],
  },
  {
    name: "ORBIT",
    role: "Marktchancen entdecken",
    stage: "BUILT_DISABLED",
    engine: "MODEL",
    summary:
      "Erster echter Spezialist: bewertet eine Marktansicht und liefert DISCOVERY-Evidenz, nie Kauf, Größe oder Route.",
    built: [
      {
        text: "Modellgestützter Worker mit semantischer Validierung",
        path: "backend/src/agents/orbit/handler.py",
      },
      {
        text: "Watch-Reviews im Early-Discovery-Scout",
        path: "backend/src/scout/service.py",
      },
    ],
    evidence: ["DISCOVERY_EVIDENCE", "discovery_watch_assessments (Scout)"],
    interfaces: [
      "market_snapshots / market_observations",
      "Reasoning-Provider (anthropic oder codex)",
    ],
    operation: {
      flags: ["ORBIT_WORKER_ENABLED=false", "REASONING_PROVIDER=disabled"],
      requires: "LLM erforderlich",
      realData:
        "Evaluationskampagne nur auf synthetischen Fällen; im lokalen Beobachtungsprofil sind ORBIT-Reviews aus.",
    },
    missing: [
      "Evaluationskampagne v2 nicht gelaufen",
      "Policy-Frage price_unavailable offen (#34)",
      "Modellbudget nicht freigegeben",
    ],
    solana: [],
  },
  {
    name: "VECTOR",
    role: "Einstieg, Invalidierung, Ziele",
    stage: "BUILT_DISABLED",
    engine: "MODEL",
    summary:
      "Schlägt Setups BREAKOUT_LONG oder PULLBACK_LONG vor; ein deterministisches Gate prüft vorher die Datenlage, ein Band prüft danach die Level.",
    built: [
      {
        text: "Setup-Worker mit Prompt, Validierung und Policy",
        path: "backend/src/agents/vector/handler.py",
      },
      {
        text: "Deterministisches Sufficiency-Gate vor dem Modell",
        path: "backend/src/agents/vector/sufficiency.py",
      },
    ],
    evidence: ["TRADE_SETUP_EVIDENCE (sicherheitskritisch)"],
    interfaces: [
      "GeckoTerminal-OHLCV (market_ohlcv_bars)",
      "liefert an PULSE, ANCHOR, SENTINEL, FUSE",
    ],
    operation: {
      flags: [
        "VECTOR_WORKER_ENABLED=false",
        "VECTOR_HISTORY_PROVIDER=disabled",
      ],
      requires: "LLM erforderlich",
      realData:
        "Nur die OHLCV-Datenquelle wurde live geprüft, kein VECTOR-Modelllauf.",
    },
    missing: ["Keine Indikatoren, kein zweiter Zeitrahmen, nur Long"],
    solana: [],
  },
  {
    name: "PULSE",
    role: "Einstiegs-Trigger",
    stage: "BUILT_DISABLED",
    engine: "DETERMINISTIC",
    summary:
      "Deterministischer Trigger-Monitor über aufgezeichnete Beobachtungen. Ausstiege liegen nicht bei PULSE, sondern in der Exit-Policy.",
    built: [
      {
        text: "PRICE_GTE, PRICE_LTE und Bereich über ein Beobachtungsfenster",
        path: "backend/src/agents/pulse/evaluator.py",
      },
    ],
    evidence: ["TRIGGER_EVIDENCE (nur bei positivem Trigger)"],
    interfaces: [
      "liest das Setup von VECTOR oder EARLY",
      "gefolgt von ANCHOR; keine Provider-Aufrufe",
    ],
    operation: {
      flags: ["PULSE_WORKER_ENABLED=false"],
      requires: "kein Modell",
      realData: "Kein Nachweis eines Laufs auf echten Daten.",
    },
    missing: ["Keine Tick-genaue Beobachtung"],
    solana: [],
  },
  {
    name: "SIGNAL",
    role: "Stimmung, soziale Aktivität, Hype gegenüber Nachfrage",
    stage: "BUILT_DISABLED",
    engine: "DETERMINISTIC_PLUS_MODEL",
    summary:
      "Sechs getrennte Achsen statt eines Scores; deterministische Qualitäts- und Manipulationsprüfung, Modell deutet die Sprache.",
    built: [
      {
        text: "Qualitäts- und Manipulationsschicht",
        path: "backend/src/agents/signal/quality.py",
      },
      {
        text: "Neynar/Farcaster-Adapter",
        path: "backend/src/agents/signal/sources/neynar.py",
      },
    ],
    evidence: ["SENTIMENT_EVIDENCE (Kennzahlen und Hashes, kein Beitragstext)"],
    interfaces: ["Neynar-API", "Reasoning-Provider", "liefert an FUSE"],
    operation: {
      flags: ["SIGNAL_WORKER_ENABLED=false", "SIGNAL_SOCIAL_PROVIDER=disabled"],
      requires: "LLM und Neynar-Schlüssel erforderlich",
      realData: "Nur ein optionaler Smoke-Test; kein dokumentiertes Ergebnis.",
    },
    missing: [
      "VERIFIED_PROJECT_LINK bleibt geschlossen (keine vertrauenswürdige Projektzuordnung)",
    ],
    solana: [],
  },
  {
    name: "ATLAS",
    role: "On-Chain-, Holder- und Wallet-Analyse",
    stage: "BUILT_DISABLED",
    engine: "DETERMINISTIC_PLUS_MODEL",
    summary:
      "Erster sicherheitskritischer Spezialist: Fakten zuerst, dann ein versioniertes Policy-Urteil CLEAR, BLOCKED oder INSUFFICIENT_DATA; ein Modell darf nur kommentieren.",
    built: [
      {
        text: "Policy atlas-policy-v1/v2",
        path: "backend/src/agents/atlas/policy.py",
      },
      {
        text: "Holder- und Creator-Quellen (Blockscout, Moralis, NodeReal, Etherscan V2)",
        path: "backend/src/agents/atlas/sources/",
      },
      {
        text: "Uniswap-V4-Pool-Zensus, Hooks und Positionskontrolle",
        path: "backend/src/agents/atlas/v4/census.py",
      },
      {
        text: "Creator-Funding-Graph V1/V2 (EVM)",
        path: "backend/src/agents/atlas/funding/graph.py",
      },
    ],
    evidence: [
      "ONCHAIN_EVIDENCE",
      "V4_POOL_CONTROL",
      "POSITION_CONTROL",
      "CREATOR_FUNDING_GRAPH",
    ],
    interfaces: [
      "Read-only RPC, Blockscout, Moralis, NodeReal, Etherscan",
      "liefert an SENTINEL, FUSE und EARLY",
    ],
    operation: {
      flags: [
        "ATLAS_WORKER_ENABLED=false",
        "ATLAS_V4_POOL_CONTROL_ENABLED=false",
        "ATLAS_FUNDING_GRAPH_ENABLED=false",
      ],
      requires: "Modell optional",
      realData:
        "Holder-Probe auf 5 Token, ein Live-Zensus und optionale Smoke-Tests; der Funding-Graph wurde nur historisch validiert.",
    },
    missing: [
      "Konzentrationsschwelle in ATLAS deaktiviert",
      "Keine Policy liest den Funding-Graphen",
      "V2/V3-LP-Kontrolle offen (#102)",
      "Keine Wallet-Clusterung von Entwicklern",
    ],
    solana: [
      {
        kind: "FUTURE_SCOPE",
        text: "Holder- und Funding-Analyse über Solana-Konten sowie Mint- und Freeze-Authority sind als künftige ATLAS-Domänen beschrieben. Die heutige Solana-Wallet-Analyse ist davon getrennt gebaut und nicht an ATLAS angebunden.",
        href: "/solana/wallets",
        linkLabel: "Wallet Intelligence ansehen (nicht von ATLAS erzeugt)",
        source: "docs/technical-handover.md §13",
      },
      {
        kind: "BUDGET_SHARE",
        text: "Das Solana-Provider-Budget hält für ATLAS einen Tagesanteil von 1.000 Credits vor; kein ATLAS-Code verbraucht ihn bisher.",
        href: "/solana/system",
        linkLabel: "System & Budget ansehen",
        source: "docs/solana-wallet-graph.md",
      },
    ],
  },
  {
    name: "ANCHOR",
    role: "Liquidität, Routen, Preiswirkung, Slippage",
    stage: "BUILT_DISABLED",
    engine: "DETERMINISTIC",
    summary:
      "Feste USD-Quote-Leiter über einen Aggregator; Kapazität typisiert BOUNDED, AT_LEAST, NONE oder UNKNOWN; Quotes höchstens 30 s alt.",
    built: [
      {
        text: "Ausführungsliquidität und Policy",
        path: "backend/src/agents/anchor/assessment.py",
      },
    ],
    evidence: ["LIQUIDITY_EXECUTION_EVIDENCE"],
    interfaces: ["KyberSwap-Quotes", "liefert an SENTINEL"],
    operation: {
      flags: [
        "ANCHOR_WORKER_ENABLED=false",
        "EXECUTION_QUOTE_PROVIDER=disabled",
      ],
      requires: "kein Modell",
      realData:
        "Optionaler Live-Smoke-Test gegen KyberSwap mit dokumentierten Abweichungsmessungen.",
    },
    missing: [
      "Erneute Quote durch einen künftigen EXECUTOR nicht implementiert",
    ],
    solana: [],
  },
  {
    name: "FUSE",
    role: "Validierte Evidenz zusammenführen",
    stage: "BUILT_DISABLED",
    engine: "DETERMINISTIC",
    summary:
      "Beratende Synthese: Lücken, Blocker und Vorsichtsfaktoren, ohne Score, Abstimmung oder Gewichte. Gibt nichts frei.",
    built: [
      {
        text: "Deterministischer Synthesizer",
        path: "backend/src/agents/fuse/synthesis.py",
      },
    ],
    evidence: ["SYNTHESIS_EVIDENCE (weder Pflicht noch sicherheitskritisch)"],
    interfaces: [
      "liest ORBIT, ATLAS, SIGNAL, VECTOR",
      "COMMANDER liest die Synthese nicht",
    ],
    operation: {
      flags: ["FUSE_WORKER_ENABLED=false"],
      requires: "kein Modell",
      realData: "Kein Nachweis eines Laufs auf echten Daten.",
    },
    missing: [
      "Vertrag für einen COMMANDER, der FUSE nutzt, ist nur dokumentiert",
    ],
    solana: [],
  },
  {
    name: "LEDGER",
    role: "Fills, Einstandspreis, Positionen, PnL, Abgleich",
    stage: "SERVICE",
    engine: "DETERMINISTIC",
    summary:
      "Deterministische Buchhaltung, maßgeblich für Positionen. Einzige Stelle, die Portfoliofakten für SENTINEL berechnet.",
    built: [
      {
        text: "apply_fill, gewichteter Einstand",
        path: "backend/src/ledger/accounting.py",
      },
      {
        text: "Portfoliofakten für SENTINEL",
        path: "backend/src/ledger/portfolio.py",
      },
    ],
    evidence: ["paper_accounts", "positions", "trades", "pnl_snapshots"],
    interfaces: ["EXECUTOR (Paper)", "SENTINEL"],
    operation: {
      flags: ["immer Teil des PAPER-Pfads"],
      requires: "kein Modell",
      realData: "Keine echten Fills.",
    },
    missing: [
      "Abgleich (Reconciliation) geplant",
      "Keine Shorts, kein Hebel, keine Steuerlose",
    ],
    solana: [],
  },
];

export function agentStatus(name: AgentName): AgentStatus {
  const found = AGENT_STATUS.find((item) => item.name === name);
  if (!found) throw new Error(`no status for ${name}`);
  return found;
}
