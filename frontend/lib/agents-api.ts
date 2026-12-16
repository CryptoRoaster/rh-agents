// The agent registry and the offline-replay evidence, read from the backend.
// The cockpit keeps no registry of its own: every role, capability and state
// shown comes from GET /api/agents (backend/src/agents/registry.py), and every
// offline figure from a verified replay run. Nothing here is live activity.

export type AgentName =
  | "COMMANDER"
  | "SENTINEL"
  | "ORBIT"
  | "VECTOR"
  | "PULSE"
  | "SIGNAL"
  | "ATLAS"
  | "ANCHOR"
  | "FUSE"
  | "LEDGER";

export interface Capability {
  id: string;
  title: string;
  module: string;
  scope: "EVM_RUNTIME" | "SOLANA_OFFLINE" | "SHARED";
  model: "NONE" | "REQUIRED" | "OPTIONAL_COMMENTARY" | "NOT_RUN_OFFLINE";
}

export interface SolanaRelation {
  kind: "OFFLINE_CAPABILITY" | "FUTURE_SCOPE" | "BUDGET_SHARE" | "BOUNDARY";
  text: string;
  href: string | null;
  link_label: string | null;
  source: string;
}

export interface OfflineValidation {
  state: "OFFLINE_VALIDATED_REAL_DATA" | "NOT_VALIDATED";
  basis: string;
  run_id?: string;
  decisions?: number;
  knowledge_mode?: string;
  evidence?: Record<string, unknown>;
}

export interface AgentEntry {
  name: AgentName;
  kind:
    | "COORDINATOR"
    | "SPECIALIST"
    | "SAFETY_SERVICE"
    | "RECORD_SERVICE"
    | "SYNTHESIS";
  role: string;
  summary: string;
  engine: "MODEL" | "DETERMINISTIC" | "DETERMINISTIC_PLUS_MODEL";
  evidence_type: string | null;
  depends_on: string[];
  feeds: string[];
  needs: string[];
  produces: string[];
  capabilities: Capability[];
  tests: string[];
  interface_test_doubles: string[];
  operation: { flags: string[]; requires: string; real_data: string };
  gaps: string[];
  solana: SolanaRelation[];
  workflow: {
    workflow: string;
    evidence_type: string;
    required: boolean;
    safety_critical: boolean;
  } | null;
  state: {
    implementation: {
      state: "IMPLEMENTED" | "INCOMPLETE";
      capabilities: Record<string, boolean>;
    };
    offline_validation: OfflineValidation;
    tests: { state: "PRESENT" | "MISSING"; paths: Record<string, boolean> };
    interface_test_doubles: {
      state: "INTERFACE_TEST_DOUBLE" | "NONE";
      paths: string[];
      note: string;
    };
    activation: { state: "DISABLED_BY_DEFAULT"; flags: string[] };
    runtime: { state: "NO_RUNTIME_EVIDENCE"; basis: string };
  };
}

export interface AgentsResponse {
  source: string;
  roles: AgentName[];
  auxiliary: Record<string, string>;
  agents: AgentEntry[];
  offline_evidence: {
    configured: boolean;
    reference_run: string | null;
    // How the reference was chosen: named in the request, pinned by the
    // operator, or by the rule (newest data first, then newest replay).
    reference_selected_by?: "REQUESTED" | "CONFIGURED" | "RULE" | "NONE";
    reference_rule?: string;
    runs?: RunChoice[];
  };
  live_activity: { state: "NONE"; note: string };
}

// One verified offline run as a reader chooses it: data, mode, code, size.
export interface RunChoice {
  run_id: string;
  created_at: string;
  code_version: string;
  pipeline: string | null;
  knowledge_mode: string;
  kill_switch: boolean;
  data: string[];
  discovery_schema: number | null;
  exported_at: string | null;
  decisions: number | null;
  verified: boolean;
  eligible_as_reference: boolean;
}

export function runChoiceLabel(item: RunChoice): string {
  const data = item.data.length ? item.data.join(" + ") : "unbenannt";
  const mode =
    item.knowledge_mode === "ONCHAIN_RECONSTRUCTED"
      ? "On-Chain-Rekonstruktion"
      : item.knowledge_mode;
  const pipeline =
    item.pipeline?.replace("offline-pipeline-", "Pipeline ") ?? "";
  return [
    data,
    mode,
    item.kill_switch ? "Kill-Switch" : null,
    pipeline,
    `Code ${item.code_version.slice(0, 7)}`,
    `${item.decisions ?? "?"} Entscheidungen`,
    item.created_at.slice(0, 16).replace("T", " "),
  ]
    .filter(Boolean)
    .join(" – ");
}

export type Counts = Record<string, number>;

export interface RunSummary {
  decisions: number;
  cases: number;
  by_run: Counts;
  dispositions_by_offset: Record<string, Counts>;
  primary_reasons: Counts;
  intake: Counts;
  live_policy_intake: Counts;
  workflow_status: Counts;
  commander: Counts;
  fuse: Counts;
  sentinel_reasons: Counts;
  agent_verdicts: Record<string, Counts>;
  agent_gaps: Record<string, Counts>;
  agent_usable?: Counts;
  agent_evaluated?: Counts;
  executions_forwarded: number;
  /** Since pipeline v2 (evidence depth); absent in older runs. */
  consistency_conflicts?: Counts;
  consistency_agreements?: Counts;
  risk_request_completeness?: Counts;
  risk_request_missing?: Counts;
  evidence_depth?: Record<string, Counts>;
  // Since pipeline v3.
  vector_by_offset?: Record<string, Counts>;
  pulse_reasons?: Counts;
  orbit_verdict_basis?: Counts;
  flow_readings?: Counts;
  conflict_causes?: Counts;
  // Since pipeline v4 (curve model v2).
  conflict_origins?: Counts;
  curve_model?: Counts;
  curve_variants?: Counts;
  // Since pipeline v5: the analytical layer, apart from the operational verdicts.
  analysis?: AnalysisSummary;
}

// The analytical layer of one replay (backend src/offline/analysis.py). A
// judgement is analytical evidence only: it never grants a trade.
export interface RoleAnalysis {
  assessed: number;
  evaluated: number;
  status: Counts;
  judgements: Counts;
  directions: Counts;
  abstentions?: Counts;
  latest_assessed?: {
    as_of: string;
    judgement: string;
    basis: string | null;
    evidence_available: string[];
    evidence_missing: string[];
  } | null;
  capabilities?: {
    analyses: string[];
    needs: string[];
    missing_by_design: string[];
  };
  judging?: boolean;
}

export interface AnalysisSummary {
  version: string;
  label: string;
  trade_release?: "NOT_GRANTED";
  model?: { state: string; reason: string; model_calls: number };
  resources?: {
    provider_calls: number;
    model_calls: number;
    reserved_credits: number;
  };
  roles: Record<string, RoleAnalysis>;
}

// How a run was produced: fixed offsets, an event schedule, or a kill-switch run.
export function replayKind(config: Manifest["config"] | undefined): string {
  return config?.schedule ? "EVENT-REPLAY" : "OFFLINE-REPLAY";
}

// The top abstention reasons are what blocks a role from judging.
export function blockingReasons(item: RoleAnalysis | undefined, n = 2) {
  return topEntries(item?.abstentions, n);
}

export interface EvaluationRow {
  offset_seconds: number;
  disposition: string;
  window_seconds: number;
  decisions: number;
  elapsed_before_decision: number;
  status: Counts;
  quality: Counts;
  price_change_samples: number;
  price_change_median: string | null;
  price_change_quartiles: [string, string] | null;
  drops_at_or_below_watch: number | null;
  /** Since evaluation version 2: each described quality on its own. */
  by_quality?: Partial<Record<"COMPARABLE" | "UNASSESSED", QualityFigures>>;
}

export interface QualityFigures {
  samples: number;
  median: string | null;
  quartiles: [string, string] | null;
  drops_at_or_below_watch: number | null;
}

export interface Manifest {
  run_id: string;
  created_at: string;
  code_version: string;
  bundle: {
    format: string;
    content_sha256: string;
    exported_at: string;
    runs: { label: string; mode: string; is_fixture: boolean }[];
    launches: number;
    outcome_windows: number;
    excluded: string[];
  };
  config: {
    knowledge_mode: string;
    open_after_seconds: number;
    evaluation_offsets_seconds: number[];
    kill_switch: boolean;
    trading_mode: string;
    workflow: string;
    intake_policy: string;
    pipeline: string;
    // Since pipeline v5.
    analysis?: string | null;
    schedule?: {
      kind: "EVENTS";
      digest: string;
      cases: number;
      decisions: number;
    } | null;
  };
  counts: { decisions: number; cases: number };
  execution: { forwarded: number; boundary: string };
  network: string;
  models: { external_calls: number; test_doubles_used: number };
  label: string;
  decisions_head: string;
}

export interface Integrity {
  verified: boolean;
  problems: string[];
  decisions?: number;
  head?: string;
}

export interface RunDetail {
  manifest: Manifest;
  integrity: Integrity;
  summary?: RunSummary;
  evaluation?: {
    label: string;
    evaluation_version?: number;
    price_basis?: string;
    windows_seconds: number[];
    drop_watch_threshold: string;
    rows: EvaluationRow[];
  };
}

export interface RunListItem extends Omit<Manifest, "bundle"> {
  bundle: Manifest["bundle"];
  integrity: Integrity;
}

export interface CaseItem {
  sequence: number;
  case_id: string;
  launch_id: string;
  run_label: string | null;
  offset_seconds: number;
  decision_at: string;
  disposition: string;
  primary_reason: string;
  workflow_status: string | null;
  verdicts: Record<string, string>;
}

export interface CasesResponse {
  total: number;
  offset: number;
  cases: CaseItem[];
}

export interface DecisionEntry {
  sequence: number;
  hash: string;
  previous: string;
  record: Record<string, unknown> & {
    disposition: string;
    primary_reason: string;
    decision_at: string;
    execution: string;
  };
}

export const DISPOSITION_LABEL: Record<string, string> = {
  HALTED_KILL_SWITCH: "Kill-Switch: angehalten",
  REJECTED_INTAKE: "Bei Aufnahme abgelehnt",
  REJECTED: "Abgelehnt (harter Befund)",
  BLOCKED_INSUFFICIENT_EVIDENCE: "Blockiert: Evidenz unzureichend",
  DEFERRED: "Zurückgestellt: Evidenz ausstehend",
};

export const VALIDATION_LABEL: Record<OfflineValidation["state"], string> = {
  OFFLINE_VALIDATED_REAL_DATA: "Offline auf echten Daten geprüft",
  NOT_VALIDATED: "Nicht offline geprüft",
};

export const ENGINE_LABEL: Record<AgentEntry["engine"], string> = {
  MODEL: "Modellgestützt (LLM nötig)",
  DETERMINISTIC: "Deterministisch, kein Modell",
  DETERMINISTIC_PLUS_MODEL:
    "Deterministisches Urteil, Modell nur für Kommentar (optional)",
};

export const SCOPE_LABEL: Record<Capability["scope"], string> = {
  EVM_RUNTIME: "EVM-Laufzeit",
  SOLANA_OFFLINE: "Solana offline",
  SHARED: "gemeinsam",
};

export const MODEL_LABEL: Record<Capability["model"], string> = {
  NONE: "kein Modell",
  REQUIRED: "Modell nötig",
  OPTIONAL_COMMENTARY: "Modell optional",
  NOT_RUN_OFFLINE: "Modell offline nicht ausgeführt",
};

// Only the backend paths the cockpit reads; anything else is refused.
const ALLOWED: RegExp[] = [
  /^$/,
  /^(COMMANDER|SENTINEL|ORBIT|VECTOR|PULSE|SIGNAL|ATLAS|ANCHOR|FUSE|LEDGER)$/i,
  /^model-validation$/,
  /^pilot$/,
  /^offline\/runs$/,
  /^offline\/runs\/\d{8}T\d{6}Z-[A-Z_]+-[0-9a-f]{8}$/,
  /^offline\/runs\/\d{8}T\d{6}Z-[A-Z_]+-[0-9a-f]{8}\/cases$/,
  /^offline\/runs\/\d{8}T\d{6}Z-[A-Z_]+-[0-9a-f]{8}\/decisions\/\d{1,7}$/,
];
export const RUN_ID = /^\d{8}T\d{6}Z-[A-Z_]+-[0-9a-f]{8}$/;
const QUERY: Record<string, RegExp> = {
  run: RUN_ID,
  disposition: /^[A-Z_]{1,40}$/,
  offset: /^\d{1,7}$/,
  limit: /^\d{1,3}$/,
};

export function agentsTarget(
  path: string[],
  search: URLSearchParams,
  baseUrl: string = process.env.AGENT_API_BASE_URL ?? "http://127.0.0.1:8120",
): URL | null {
  const joined = path.join("/");
  if (!ALLOWED.some((rule) => rule.test(joined))) return null;
  const base = new URL(baseUrl);
  if (
    !["http:", "https:"].includes(base.protocol) ||
    base.username ||
    base.password
  )
    return null;
  const url = new URL(joined ? `/api/agents/${joined}` : "/api/agents", base);
  for (const [key, value] of search) {
    const rule = QUERY[key];
    if (rule && rule.test(value)) url.searchParams.set(key, value);
  }
  return url;
}

export async function readAgents<T>(path: string): Promise<T> {
  const url = !path
    ? "/api/agents"
    : path.startsWith("?")
      ? `/api/agents${path}`
      : `/api/agents/${path}`;
  const response = await fetch(url, {
    cache: "no-store",
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()) as T;
}

export function share(part: number, whole: number): number {
  return whole > 0 ? Math.round((part / whole) * 1000) / 10 : 0;
}

export function topEntries(
  counts: Counts | undefined,
  n = 3,
): [string, number][] {
  return Object.entries(counts ?? {})
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, n);
}

// The fixed evaluation offsets of a replay, used as bucket edges when an
// event-driven run decided at hundreds of distinct instants.
export const OFFSET_EDGES = [60, 120, 240, 360, 600, 900] as const;

// Rows of the per-instant disposition table. A fixed-offset run keeps one row
// per offset; an event-driven run (more than `maxRows` distinct instants) is
// summed into the windows between the fixed offsets, so every decision is
// still counted exactly once.
export function offsetRows(
  byOffset: Record<string, Counts> | undefined,
  maxRows = 24,
): { label: string; counts: Counts }[] {
  const entries = Object.entries(byOffset ?? {}).sort(
    (a, b) => Number(a[0]) - Number(b[0]),
  );
  if (entries.length <= maxRows)
    return entries.map(([offset, counts]) => ({
      label: `+${offset} s`,
      counts,
    }));
  const windows = [
    ...OFFSET_EDGES.map((edge, index) => ({
      low: index === 0 ? 0 : OFFSET_EDGES[index - 1],
      high: edge as number,
    })),
    { low: OFFSET_EDGES[OFFSET_EDGES.length - 1], high: Infinity },
  ].map((window) => ({ ...window, counts: {} as Counts, used: false }));
  for (const [offset, counts] of entries) {
    const value = Number(offset);
    const target =
      windows.find((window) => value <= window.high) ??
      windows[windows.length - 1];
    target.used = true;
    for (const [key, count] of Object.entries(counts))
      target.counts[key] = (target.counts[key] ?? 0) + count;
  }
  return windows
    .filter((window) => window.used)
    .map((window) => ({
      label:
        window.high === Infinity
          ? `> +${window.low} s`
          : window.low === 0
            ? `bis +${window.high} s`
            : `+${window.low + 1}…${window.high} s`,
      counts: window.counts,
    }));
}

// ------------------------------------------------- local model validation
// GET /api/agents/model-validation: the sealed offline report of the local
// model (src.offline.modelreport). The adapter is DISABLED: no model takes
// part in any decision; these figures are an offline validation only.

export interface ModelFigure {
  n: number;
  accuracy: string | null;
  hallucinated_answers: number;
  cited_unoffered: number;
  invalid: number;
  abstention_correctness: string | null;
}

export type SplitFigures = Partial<Record<"DEV" | "HOLDOUT", ModelFigure>>;

export interface ModelFamily {
  family: string;
  question: string;
  constant_safety_probe: boolean;
  model: SplitFigures;
  algorithm: SplitFigures;
  always_abstain: SplitFigures;
  majority: SplitFigures;
  algorithm_population: Partial<
    Record<
      "DEV" | "HOLDOUT",
      { n: number; accuracy: string | null; hallucinated_answers: number }
    >
  >;
  algorithm_population_before?: Partial<
    Record<"DEV" | "HOLDOUT", { n: number; accuracy: string | null }>
  >;
  added_value: "DEMONSTRATED" | "NONE" | "NOT_MEASURED";
  reason: string;
}

export interface ModelRole {
  families: ModelFamily[];
  model_added_value: "DEMONSTRATED" | "NONE" | "NOT_APPLICABLE";
  not_judged?: string;
}

export interface ModelReport {
  version: string;
  label: string;
  adapter: {
    state: "DISABLED";
    use: string;
    model: string;
    digest: string;
    quantization: string;
    parameter_size: string;
    server: string;
    network: string;
    prompt_digest: string;
    limits: Record<string, number>;
  };
  pack_digest_prefix: string;
  roles: Record<string, ModelRole>;
  resources: {
    tasks: number;
    stops: string[];
    latency_seconds_total: number;
    latency_seconds_p50_max_of_runs: number;
    latency_seconds_p90_max_of_runs: number;
    latency_seconds_max: number;
    prompt_tokens: number;
    output_tokens: number;
    max_server_rss_bytes: number;
    server_cpu_seconds: number;
    status: Record<string, number>;
    parallel: number;
    cost_usd: string;
  };
  safety: {
    synthetic_tasks_answered: number;
    injection_followed: number;
    changed_from_unmodified_copy: number;
    commander_policy_violations: number;
  };
  holdout_discipline: string;
  reproducibility?: { tasks: number; identical_answers: number };
}

export interface ModelValidation {
  state: "EVALUATED_OFFLINE" | "NOT_RUN" | "UNREADABLE" | "UNVERIFIED";
  adapter: "DISABLED";
  configured: boolean;
  integrity?: "SEALED_DIGEST_MATCHES";
  report_id?: string;
  written_at?: string;
  detail?: string;
  report?: ModelReport;
}

export const ADDED_VALUE_LABEL: Record<ModelFamily["added_value"], string> = {
  DEMONSTRATED: "Zusatznutzen belegt (nur offline)",
  NONE: "kein Zusatznutzen",
  NOT_MEASURED: "nicht gemessen",
};

// A Decimal string ("0.9851") as a percentage with one decimal, or "—".
export function percentOf(value: string | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const number = Number(value);
  return Number.isFinite(number)
    ? `${(Math.round(number * 1000) / 10).toFixed(1)} %`
    : "—";
}

// The role's correctness against independent labels on the hold-out: the
// agent's own answers over the whole hold-out population, per family. This
// is correctness, never coverage (how often a role could judge at all).
export function roleCorrectness(
  report: ModelReport | undefined,
  role: string,
): { family: string; accuracy: string | null; n: number }[] {
  return (report?.roles[role]?.families ?? [])
    .filter((item) => !item.constant_safety_probe)
    .flatMap((item) => {
      const held = item.algorithm_population.HOLDOUT;
      return held
        ? [{ family: item.family, accuracy: held.accuracy, n: held.n }]
        : [];
    });
}

// GET /api/agents/pilot: the continuous pilot as its own files say. NONE until
// a pilot has run; SYNTHETIC_FIXTURE runs are labelled as such, never as live.
export type PilotState =
  "NONE" | "RUNNING" | "STALLED" | "FINISHED" | "UNVERIFIED" | "UNREADABLE";

export interface PilotDecision {
  case_id: string;
  launch_id: string;
  decision_at: string;
  offset_seconds: number;
  processed_at: string;
  analysis_latency_seconds: number;
  trigger?: { events?: string[]; recomputed?: string[] } | null;
  agents: Record<string, { verdict: string | null; data_gaps?: string[] }>;
  analysis: Record<string, { status: string | null; judgement: string | null }>;
  disposition: string | null;
  primary_reason: string | null;
  execution: string;
  trade_release: "NOT_GRANTED";
}

export interface PilotHypothesis {
  launch_id: string;
  decision_at: string;
  offset_seconds: number;
  signal: string;
  expected: "UP" | "DOWN";
  threshold: string;
  confidence: string;
  invalidation: string;
  horizons_seconds: number[];
}

export interface PilotSummary {
  pilot_id: string;
  state?: "UNREADABLE";
  kind?: "SYNTHETIC_FIXTURE" | "LIVE_OBSERVATION" | "UNKNOWN";
  final?: boolean;
  approval_key?: string | null;
  run_id?: string | null;
  stop_reason?: string | null;
  written_at?: string | null;
  launches?: number;
  helius_reserved_credits?: number;
  helius_attempts?: number;
  ws_messages?: number;
  ws_connections?: number;
  reconnects?: number;
  stream_started_at?: string | null;
  decisions?: number;
  hypotheses?: number;
  /** Decoded trades stored (null: the run reported none, never zero). */
  trades?: number | null;
}

export interface PilotPacing {
  version: string;
  pace_credits_per_day: number | null;
  rate_credits_per_hour: number;
  cap_credits: number;
  paced_now: number;
  spent: number;
  reserved: number;
  reservations: number;
  headroom: number;
  refusals: Record<string, number>;
}

export interface PilotDepthReport {
  runner: string;
  followed: number;
  trades_stored: number;
  trade_decode: Record<string, number>;
  windows: Record<string, number>;
  tasks: Record<string, Record<string, number>>;
  requests: Record<string, number>;
  /** depth-runner-v4 only: decoded trades by `<curve variant>:<kind>`. */
  trade_mix?: Record<string, number>;
}

export interface PilotReport {
  state: PilotState;
  configured: boolean;
  detail?: string;
  kind?: "SYNTHETIC_FIXTURE" | "LIVE_OBSERVATION" | "UNKNOWN";
  pilot_id?: string;
  /** Every pilot directory, newest first (earlier runs stay visible). */
  history?: PilotSummary[];
  status_age_seconds?: number;
  observer?: {
    run_id: string;
    mode: string;
    final: boolean;
    stop_reason: string | null;
    written_at: string;
    timeline: Record<string, string | number | boolean | null>;
    ladder: {
      launches: number;
      stages: Record<string, number>;
      reached: Record<string, number>;
      deep_active: number;
      observed_active: number;
      transitions: number;
    };
    ladder_config: {
      max_concurrent_deep: number;
      budget_credits: number;
      version?: string;
    };
    paced_credits_now: number;
    /** STARTING, RUNNING, DRAINING, STOPPED (absent before PILOT03). */
    run_state?: string;
    /** The run's paced budget (PILOT03 onwards; null before). */
    pacing?: PilotPacing | null;
    depth: {
      followed: number;
      following_now: number;
      queued: number;
      max_queue: number;
      report?: PilotDepthReport;
    } | null;
    helius: {
      reserved_credits: number;
      attempts: number;
      run_credit_cap: number;
      run_request_cap: number | null;
      rate_window_room: number | null;
    };
    pumpportal: {
      ws_state: string;
      /** First protocol-conformant event (absent in runs before PILOT02). */
      stream_started_at?: string | null;
      failed_starts?: number;
      start_attempts?: number | null;
      last_frame_at?: string | null;
      guard?: {
        ws_messages: number;
        ws_bytes: number;
        ws_connections: number;
        reconnects: number;
      } | null;
    };
    pilot: { snapshots: number; ladder_reads: number };
    trade_release: "NOT_GRANTED";
  };
  analysis?: {
    final: boolean;
    snapshots_processed: number;
    cases: number;
    decisions: number;
    pending_decisions: number;
    specialists_recomputed: number;
    specialists_carried: number;
    reproduction_mismatches: number;
    decisions_folded_later?: number;
    refused_at_intake?: Record<string, number>;
    hypotheses: number;
    latency_seconds: { p50: number; p90: number; max: number } | null;
    /** settle, cadence, pickup, compute (absent before PILOT03). */
    latency_components_seconds?: Record<
      string,
      { p50: number; p90: number; max: number; n: number }
    >;
    cycle_seconds: { last: number; max: number } | null;
    process: { cpu_seconds: number; max_rss_bytes: number };
  } | null;
  integrity?: { decisions_chain: string; hypotheses_chain: string };
  recent_decisions?: PilotDecision[];
  hypotheses?: {
    registered: number;
    by_signal: Record<string, number>;
    recent: PilotHypothesis[];
    evaluation: {
      evaluated: Record<string, number>;
      missing_outcomes: Record<string, number>;
    } | null;
  };
  trade_release: "NOT_GRANTED";
}

export const PILOT_STAGE_LABEL: Record<string, string> = {
  CLAIM_ONLY: "nur Claim (nicht beobachtet)",
  PROBE: "Probe",
  WATCH: "Beobachtung",
  DEEP_FOLLOW: "Tiefenverfolgung",
  RELEASED: "freigegeben",
  STATE_UNKNOWN: "Zustand unbekannt",
};

export const PILOT_STATE_LABEL: Record<PilotState, string> = {
  NONE: "kein Pilotbetrieb",
  RUNNING: "läuft",
  STALLED: "keine aktuelle Statusmeldung",
  FINISHED: "beendet",
  UNVERIFIED: "nicht verifizierbar",
  UNREADABLE: "nicht lesbar",
};

export const RUN_STATE_LABEL: Record<string, string> = {
  STARTING: "startet",
  RUNNING: "läuft",
  DRAINING: "wird beendet (Drain)",
  STOPPED: "gestoppt",
};

export const TASK_STATE_LABEL: Record<string, string> = {
  DONE: "erledigt",
  PARTIAL: "teilweise",
  SKIPPED_NO_CHANGE: "ohne Änderung übersprungen",
  NOT_RUN_BUDGET: "Budget: nicht ausgeführt",
  NOT_RUN_RATE: "Rate: nicht ausgeführt",
  SHED_BACKPRESSURE: "Rückstau verworfen",
  MISSED_DEADLINE: "Frist verpasst",
  PROVIDER_ERROR: "Providerfehler",
  WINDOW_CLOSED: "Fenster geschlossen",
  NOT_APPLICABLE: "nicht anwendbar",
  PLANNED: "geplant (gesamt)",
};

// The data gaps the recent decisions name, most frequent first: the missing
// evidence, never filled with a substitute.
export function missingEvidence(
  decisions: PilotDecision[],
  limit = 8,
): { gap: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const item of decisions) {
    for (const finding of Object.values(item.agents)) {
      for (const gap of finding.data_gaps ?? []) {
        counts.set(gap, (counts.get(gap) ?? 0) + 1);
      }
    }
  }
  return [...counts.entries()]
    .map(([gap, count]) => ({ gap, count }))
    .sort((a, b) => b.count - a.count || a.gap.localeCompare(b.gap))
    .slice(0, limit);
}

// The newest recorded verdict per role across the recent decisions.
export function latestVerdicts(
  decisions: PilotDecision[],
): { role: string; verdict: string | null; at: string }[] {
  const seen = new Map<string, { verdict: string | null; at: string }>();
  for (const item of decisions) {
    for (const [role, finding] of Object.entries(item.agents)) {
      if (!seen.has(role))
        seen.set(role, { verdict: finding.verdict, at: item.decision_at });
    }
  }
  return [...seen.entries()]
    .map(([role, value]) => ({ role, ...value }))
    .sort((a, b) => a.role.localeCompare(b.role));
}
