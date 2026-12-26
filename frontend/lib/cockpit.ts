// Solana Intelligence cockpit: types of the per-run intelligence API, German
// labels and formatting. Pure helpers only; every value shown is either read
// from the API or explicitly "unbekannt" — never filled in.

import { untrustedText } from "./solana";

// --- runs and selection -----------------------------------------------------------

export const ALL_RUNS = "all";

export interface RunInfo {
  run_id: string;
  label: string;
  approval_key: string;
  mode: string;
  is_fixture: boolean;
  started_at: string;
  scope_start: string;
  stopped_at: string | null;
  stop_reason: string | null;
  duration_seconds: number;
  finished: boolean;
}

export interface RunCatalogEntry extends RunInfo {
  launches: number;
  dq_records: "STORED" | "HISTORICAL_NO_DQ_RECORDS";
  launch_quality_records: number;
  approval_credits_limit: number | null;
  approval_requests_limit: number | null;
  credits_reserved: number | null;
  requests: number | null;
  // Present when the cockpit reads more than one observation database.
  database?: string;
  schema_version?: number;
}

export interface RunCatalog {
  runs: RunCatalogEntry[];
  default_run_id: string | null;
  unattributed_launches: number;
  overlaps: [string, string][];
  attribution: string;
  databases?: { name: string; schema_version: number }[];
  all_runs_scope?: string;
}

// --- depth collection (discovery schema 4, LIVE04) -----------------------------------

export interface DepthUnavailable {
  available: false;
  reason: string;
  schema_version?: number;
  database?: string;
}

export interface RunDepthFollowed {
  launch_id: string;
  rank: number;
  // How the launch was chosen: "paced-first-come-v1", or (LIVE05)
  // "mayhem-targeted-v1" (taken for its decoded mayhem mode). Absent: older API.
  rule?: string;
  mint: string | null;
  symbol: string | null;
  name: string | null;
  detected_at: string;
  follow_until: string;
  buys: number;
  sells: number;
  windows: Record<string, number>;
  holder_reads: number;
  creator_funding: string | null;
  funding_depth: number | null;
}

export interface RunDepth {
  available: true;
  schema_version: number;
  database?: string;
  run_id: string;
  run_label: string;
  followed: RunDepthFollowed[];
  tasks: Record<string, Record<string, number>>;
  task_reasons: Record<string, number>;
  task_cost: { requests: number; reserved_credits: number };
  trades: { buys: number; sells: number };
  windows: Record<string, number>;
  funding: Record<string, number>;
  claim: {
    approval_key: string;
    claimed_at: string;
    code_version: string;
    limits_digest: string;
    duration_seconds: number;
  } | null;
  run_budget: {
    provider: string;
    credits_reserved: number;
    credits_limit: number | null;
    requests: number;
    requests_limit: number | null;
    exhausted: string | null;
  }[];
  note: string;
}

export interface LaunchDepthTrade {
  signature: string;
  event_index: number;
  slot: number;
  side: "BUY" | "SELL";
  trader: string;
  base_raw: string;
  quote_raw: string;
  occurred_at: string | null;
  occurred_at_basis: string | null;
  received_at: string;
}

export interface LaunchDepthWindow {
  start: string;
  end: string;
  complete: boolean;
  trades: number | null;
  buys: number | null;
  sells: number | null;
  unique_buyers: number | null;
  price_change: string | null;
  incomplete_reasons: string[] | null;
  curve_unchanged: boolean;
}

export interface LaunchDepthHolders {
  read_at: string;
  status: string;
  offset_seconds: number | null;
  accounts_seen: number | null;
  top1_share_excl_curve: string | null;
  top10_share_excl_curve: string | null;
  curve_held_share: string | null;
  creator_among_top: boolean | null;
  // LIVE05: the creator's own holding where the largest accounts show it.
  creator_holding?:
    "AMONG_LARGEST" | "NOT_AMONG_LARGEST" | "CREATOR_UNKNOWN" | null;
  creator_held_share?: string | null;
}

export interface LaunchDepthFunding {
  wallet: string;
  depth: number;
  role: string;
  coverage: string;
  history_signatures: number | null;
  history_complete: boolean | null;
  funder: string | null;
  funding_lamports: number | string | null;
  funding_block_time: string | null;
  relation: string | null;
}

export interface LaunchDepth {
  available: true;
  schema_version: number;
  database?: string;
  rank: number;
  detected_at: string;
  follow_until: string;
  trades: LaunchDepthTrade[];
  trades_shown_limit: number;
  trades_truncated_in_view: boolean;
  windows: LaunchDepthWindow[];
  holders: LaunchDepthHolders[];
  curve: {
    read_at: string;
    slot: number | null;
    status: string;
    price_lamports_per_raw: string | null;
    // LIVE05: "TRADE_WINDOW" for the read right before a trade window.
    read_for?: "TRADE_WINDOW" | "CURVE_PATH";
    is_mayhem_mode?: boolean | null;
    complete: boolean | null;
  }[];
  funding: LaunchDepthFunding[];
  tasks: {
    need: string;
    state: string;
    reason: string | null;
    due_at: string;
    finished_at: string | null;
    requests: number;
    reserved_credits: number;
  }[];
  note: string;
}

export interface Selection {
  scope: "RUN" | "ALL";
  run_id: string | null;
  label: string;
  mixed: boolean;
  note: string | null;
}

// --- overview ------------------------------------------------------------------------

export interface Overview {
  now: string;
  selection: Selection;
  observation: {
    latest_run: RunInfo | null;
    running: boolean;
    runs: number;
    active_processes: string;
  };
  discovery: {
    launches: number;
    phases: Record<string, number>;
    modes: Record<string, number>;
    mode_basis: string;
    migrations_matched: number | null;
    migrations_unmatched: number | null;
  };
  coverage: {
    dq_records: { run: string | null; dq_records: string }[];
    value_classes: Record<string, number>;
    creation_time_unknown: number;
    holders_read: number;
  };
  anomalies: {
    launches_review: number;
    launches_watch: number;
    by_code: Record<string, number>;
    top_review: SignalLaunch[];
    note: string;
  };
  budget: {
    run: string;
    approval_credits_limit: number | null;
    credits_reserved: number;
    credits_billed: number | null;
    billed_basis: string;
  }[];
}

// --- data quality -------------------------------------------------------------------

export interface TimeSourceSummary {
  launches: number;
  creation_on_chain: number;
  creation_unknown: number;
  upper_bound_only: number;
  sources: {
    source: string;
    meaning: string;
    quality: string;
    available_for: number | null;
  }[];
  strategy: string[];
}

export interface RunQuality {
  run: RunInfo | null;
  launches: number;
  dq_records: "STORED" | "HISTORICAL_NO_DQ_RECORDS";
  dq_records_note: string | null;
  stored: {
    available: boolean;
    launch_quality: number;
    launches_without_record: number;
    by_mode: Record<string, number>;
    price_quality: Record<string, number>;
    liquidity_quality: Record<string, number>;
    outcome_quality: number;
    outcome_by_status: Record<string, number>;
    outcome_pending: number;
    outcome_comparable: number;
    outcome_by_price_evidence: Record<string, number>;
    diagnostic_samples: number;
    samples_by_class: Record<string, number>;
    schema_findings: number;
    findings_by_kind: Record<string, number>;
  };
  derived: {
    basis: string;
    launches: {
      by_mode?: Record<string, number>;
      price_quality?: Record<string, number>;
      liquidity_quality?: Record<string, number>;
    };
    outcomes: Record<
      string,
      { windows: number; measured: number; comparable: number }
    >;
  };
  windows: {
    total: number;
    with_dq_record: number;
    without_dq_record: number;
    by_window: Record<string, Record<string, number>>;
    value_classes: Record<string, number>;
  };
  time_sources: TimeSourceSummary;
}

export interface QualityReport {
  now: string;
  selection: Selection;
  schema_version: number;
  runs: RunQuality[];
}

// --- rug intelligence ---------------------------------------------------------------

export type SignalLevel = "REVIEW" | "WATCH" | "CONTEXT";

export interface Signal {
  code: string;
  level: SignalLevel;
  value: unknown;
  basis: string;
  evidence: Record<string, unknown>;
  limit: string;
}

export interface SignalLaunch {
  launch_id: string;
  mint: string | null;
  symbol: string | null;
  name: string | null;
  creator: string | null;
  discovered_at: string;
  review: number;
  watch: number;
  context: number;
  signals: Signal[];
}

export interface SignalRule {
  code: string;
  scope: "LAUNCH" | "STREAM";
  basis: string;
  origin: string;
  limit: string;
  levels: string;
}

export interface StreamSignal extends SignalRule {
  level: SignalLevel;
  count: number;
  samples_kept: number;
  samples: {
    received_at: string;
    mint: unknown;
    symbol: unknown;
    name: unknown;
    cause: unknown;
  }[];
  by_finding?: Record<string, Record<string, number>>;
}

export interface WalletCoverage {
  available: boolean;
  reason?: string;
  creators?: number;
  known_to_wallet_memory?: number;
  history_analysed?: number;
  with_funding_edge?: number;
  unknown?: number;
  funding_edges_total?: number;
  note?: string;
}

export interface RugReport {
  selection: Selection;
  rules_version: string;
  levels: SignalLevel[];
  thresholds: Record<string, string>;
  catalog: SignalRule[];
  summary: {
    launches_assessed: number;
    launches_review: number;
    launches_watch_only: number;
    launches_without_signal: number;
    by_code: Record<string, number>;
    by_level: Record<string, number>;
  };
  launches: { total: number; items: SignalLaunch[] };
  stream: StreamSignal[];
  coverage: {
    holders_read: number;
    mint_read: number;
    launches: number;
    wallet_funding: WalletCoverage;
  };
  disclaimer: string;
}

// --- monitoring ------------------------------------------------------------------------

export interface ReplayPass {
  at: string;
  credits: number;
  due: number;
  hot: number;
  warm: number;
  cold: number;
  holders: number;
  degraded: string[];
}

export interface Replay {
  kind: "SIMULATION";
  available?: boolean;
  reason?: string;
  policy_version?: string;
  policy?: Record<string, number>;
  launches?: number;
  simulated?: {
    credits: number;
    credits_per_hour: number;
    curve_reads: number;
    holder_reads: number;
    passes: number;
    due_windows_in_run: number;
    due_windows_read_on_time: number;
    degraded_passes: Record<string, number>;
  };
  recorded?: {
    credits_reserved: number | null;
    requests: number | null;
    by_method: Record<string, number> | null;
    curve_reads: number;
    holder_reads: number;
    due_windows_in_run: number;
    due_windows_measured: number;
  } | null;
  timeline?: ReplayPass[];
  decisions?: {
    at: string;
    read: Record<string, number>;
    credits: number;
    room: number;
    degraded: string[];
    why: string;
  }[];
  cost_basis?: string;
  note?: string;
}

// The prepared, disabled next collection (simulated on recorded runs).
export interface PlannerSimulation {
  label: string;
  basis: "SIMULATED";
  policy: string;
  launches: number;
  launches_recorded: number;
  tasks: number;
  requests: number;
  reserved_credits: number;
  expected_credits_known_methods: number;
  expected_unknown_calls: number;
  peak_rps: number;
  peak_concurrency: number;
  peak_rate_window_credits: number;
  limits_held: boolean;
  stopped: string | null;
  coverage: Record<string, number>;
  agent_coverage: Record<string, Record<string, number>>;
  states: Record<string, number>;
  note: string;
}

export interface CostCalibration {
  rules: string;
  status: string;
  methods: Record<string, string>;
  reservations_changed: boolean;
  note: string;
}

export interface CollectionPlan {
  selection: Selection;
  plan: string;
  enabled: boolean;
  authorized: boolean;
  approval_key: null;
  status: "PREPARED_DISABLED";
  goals_detail: Record<string, string>;
  scope: Record<string, string | number | string[]>;
  cost_model: {
    method: string;
    reserved_credits: number;
    expected_credits: number | null;
    expected_basis: string;
  }[];
  /** Since the cost calibration was prepared; absent on an older API. */
  cost_model_version?: string;
  cost_calibration?: CostCalibration;
  limits: {
    helius: Record<string, number>;
    pumpportal: Record<string, number | string[]>;
  };
  abort_conditions: string[];
  required_migrations: {
    database: string;
    version: number;
    description: string;
  }[];
  procedure: Record<"backup" | "activation" | "deactivation", string[]>;
  offline_evaluation: string[];
  open_decisions: {
    id: string;
    question: string;
    options: string[];
    risk: string;
  }[];
  simulation: PlannerSimulation[];
}

export interface RunCoverage {
  run: RunInfo;
  stop_reason: string | null;
  timeline: {
    phases: Record<string, string | null>;
    approved_seconds: number | null;
    local_drain_seconds: number | null;
    local_drain_limit_seconds: number | null;
    helius_requests_after_window: number | null;
    helius_in_flight: number | null;
    recorded: boolean;
    note: string | null;
  };
  launches: number;
  curve_reads: {
    total: number;
    launches_without_read: number;
    max_per_launch: number;
  };
  holder_reads: { launches_read: number; launches_not_read: number };
  finality: Record<string, number>;
  creation_time_unknown: number;
  gaps: { started_at: string; ended_at: string; reason: string }[];
  reconnects: number | null;
  provider_errors: Record<string, number>;
  passes: number;
  diagnostics: {
    kept_by_class: Record<string, number>;
    dropped_by_class: Record<string, number>;
    bounds: Record<string, number> | null;
    recorded: boolean;
  };
  coverage_note: string | null;
}

export interface MonitoringReport {
  selection: Selection;
  runs: {
    coverage: RunCoverage;
    windows: Record<string, Record<string, number>>;
    replay: Replay;
  }[];
  active_monitoring: string;
}

// --- system & budget -------------------------------------------------------------------

export interface CreditView {
  reserved: number;
  reserved_basis: string;
  expected: number | null;
  expected_basis: string;
  billed: number | null;
  billed_basis: string;
  billed_source?: string;
  dashboard_before?: number;
  dashboard_after?: number;
  other_usage_between_readings?: string;
}

export interface ApprovalView {
  provider: string;
  credits_limit: number | null;
  requests_limit: number | null;
  ws_messages_limit: number | null;
  ws_bytes_limit: number | null;
  reconnects_limit: number | null;
  usage: {
    requests: number;
    http_attempts: number;
    credits_reserved: number;
    ws_messages: number;
    ws_bytes: number;
    reconnects: number;
    by_method: Record<string, number>;
    exhausted: string | null;
  };
  credits: CreditView;
}

export interface GuardView {
  guard: string;
  applies_to: string;
  limits: Record<string, number | null>;
  counters: Record<string, number | null>;
  exhausted: string | null;
}

export interface SharedPeriod {
  provider: string;
  period: string;
  period_start: string;
  credits_used: number;
  credits_limit: number | null;
  requests: number;
  requests_limit: number | null;
  shared: boolean;
}

export interface BudgetReport {
  selection: Selection;
  provider_plan: {
    provider: string;
    monthly_credits: number;
    requests_per_second: number;
    basis: string;
  };
  runs: {
    run: RunInfo;
    approval: ApprovalView[];
    technical_guards: GuardView[];
    run_guards: Record<string, unknown> | null;
  }[];
  shared_periods: SharedPeriod[];
  reservation_model: {
    method: string;
    reserved: number;
    expected: number | null;
    expected_basis: string;
    conservative: boolean;
  }[];
  reservation_decision: {
    getTransaction_reserved: number;
    kept: boolean;
    why: string;
  };
  note: string;
}

// --- paths (always through the read-only proxy) -------------------------------------------

export function withRun(path: string, run: string | null): string {
  if (!run) return path;
  const [base, query = ""] = path.split("?");
  const params = new URLSearchParams(query);
  params.set("run", run);
  return `${base}?${params}`;
}

export function tokenListPath(options: {
  run: string | null;
  sort: "age" | "score";
  phase: string | null;
  mode: string | null;
  priceQuality: string | null;
  search: string;
  offset: number;
}): string {
  const query = new URLSearchParams({
    sort: options.sort,
    limit: "50",
    offset: String(options.offset),
  });
  if (options.run) query.set("run", options.run);
  if (options.phase) query.set("phase", options.phase);
  if (options.mode) query.set("mode", options.mode);
  if (options.priceQuality) query.set("price_quality", options.priceQuality);
  const search = cleanSearch(options.search);
  if (search) query.set("search", search);
  return `launches?${query}`;
}

// Free text for the token search: letters, digits, space, dot, dash and
// underscore only, at most 64 characters (the proxy enforces the same rule).
export function cleanSearch(value: string): string {
  return value
    .replace(/[^\p{L}\p{N} ._-]/gu, "")
    .trim()
    .slice(0, 64);
}

// --- German labels -----------------------------------------------------------------------

const LABELS: Record<string, string> = {
  // wallet funding reasons
  PROVIDER_ARCHIVE_COMPLETENESS_NOT_VERIFIED:
    "Vollständigkeit des Provider-Archivs nicht geprüft",
  FIRST_FUNDING_UNKNOWN: "Erste Finanzierung unbekannt",
  NO_FUNDING_EDGE_IN_MEMORY: "Keine Funding-Kante in der Datenbank",
  // outcome exclusion reasons and stop reasons
  MODE_MAYHEM: "Mayhem-Modus",
  MODE_UNKNOWN: "Modus unbekannt",
  MODE_FIELD_NOT_IN_ACCOUNT: "Modusfeld fehlt im Konto",
  MODE_READS_DISAGREE: "Moduslesungen widersprechen sich",
  NO_DECODED_CURVE_READ: "keine dekodierte Kurvenlesung",
  CURVE_COMPLETE_LIQUIDITY_LEFT_THE_CURVE:
    "Kurve abgeschlossen, Liquidität abgezogen",
  HTTP_ATTEMPTS_EXHAUSTED: "HTTP-Versuche erschöpft",
  RECONNECTS_EXHAUSTED: "Reconnects erschöpft",
  RETRY_BUDGET_EXHAUSTED: "Wiederholungsbudget erschöpft",
  RPC_REQUESTS_EXHAUSTED: "RPC-Anfragen erschöpft",
  WS_BYTES_EXHAUSTED: "Stream-Bytes erschöpft",
  WS_MESSAGES_EXHAUSTED: "Stream-Nachrichten erschöpft",
  TRANSPORT_ERROR: "Transportfehler",
  NO_OBSERVER_RUN: "kein Beobachtungslauf aufgezeichnet",
  HEARTBEAT_STALE: "Heartbeat veraltet",
  UNVERIFIED_ON_CHAIN: "nicht on-chain bestätigt",
  // value classes
  MEASURED: "Gemessen",
  MEASURED_WITHOUT_DQ: "Gemessen, ohne DQ-Eintrag",
  NOT_COMPARABLE: "Nicht vergleichbar",
  PENDING: "Ausstehend",
  MISSING: "Fehlend",
  TERMINAL_STATUS: "Ohne Messung abgeschlossen",
  DERIVED: "Abgeleitet",
  // window classes
  MEASURED_COMPARABLE: "Gemessen, vergleichbar",
  MEASURED_NOT_COMPARABLE: "Gemessen, nicht vergleichbar",
  MEASURED_NO_DQ_RECORD: "Gemessen, ohne DQ-Eintrag",
  DUE_AFTER_RUN: "Fällig nach Laufende",
  PENDING_OVERDUE: "Im Lauf fällig, nicht gemessen",
  CURVE_CLOSED: "Kurve geschlossen",
  NO_REFERENCE: "Ohne Referenzpreis",
  INCOMPLETE_OBSERVATION: "Beobachtung unvollständig",
  // DQ records
  STORED: "DQ-Einträge gespeichert",
  HISTORICAL_NO_DQ_RECORDS: "Historisch, ohne DQ-Einträge",
  // signal levels
  REVIEW: "Prüfen",
  WATCH: "Beobachten",
  CONTEXT: "Kontext",
  // phases and modes
  BONDING_CURVE: "Bonding Curve",
  CURVE_COMPLETE: "Kurve vollständig",
  MIGRATED: "Migriert",
  STANDARD: "Standard",
  MAYHEM: "Mayhem",
  UNKNOWN: "Unbekannt",
  VERIFIED: "Verifiziert",
  VIRTUAL_ADJUSTED: "Virtuell bereinigt",
  UNVERIFIED: "Unverifiziert",
  REAL_RESERVES: "Echte Reserven",
  // finality
  FINALIZED: "Finalisiert",
  PROCESSED: "Verarbeitet",
  CONFIRMED: "Bestätigt",
  DROPPED: "Verworfen",
  FAILED: "Fehlgeschlagen",
  UNCHECKED: "Nicht geprüft",
  // stop reasons
  DURATION_REACHED: "Laufzeit erreicht",
  STOP_REQUESTED: "Stopp angefordert",
  STOPPED: "Gestoppt",
  // bases
  PROVIDER_STATED: "Provider-Angabe",
  DERIVED_AT_READ_TIME: "Beim Lesen abgeleitet",
  MIXED: "Gespeichert und abgeleitet",
  ON_CHAIN: "On-Chain",
  HOST_CLOCK: "Host-Uhr",
  PROVIDER_CONFIRMED: "Per Provider-Dashboard abgeglichen",
  DOCUMENTED: "Laut Dokumentation",
  DOCUMENTATION_CONFLICT: "Dokumentation widersprüchlich",
  NOT_CONFIRMED_BY_PROVIDER: "Nicht vom Provider bestätigt",
  LEDGER_RESERVATION: "Ledger-Reservierung",
};

const SIGNALS: Record<string, string> = {
  SERIAL_CREATOR: "Serien-Ersteller",
  LARGE_CREATOR_INITIAL_BUY: "Großer Erstkauf des Erstellers",
  HOLDER_CONCENTRATION: "Konzentrierte Halter",
  ACTIVE_AUTHORITY: "Aktive Mint- oder Freeze-Authority",
  RESTRICTIVE_EXTENSION: "Einschränkende Token-Erweiterung",
  PRICE_DROP_OBSERVED: "Beobachteter Kurseinbruch",
  SHARED_FUNDING_SOURCE: "Gemeinsame Finanzierungsquelle",
  CLAIM_NOT_CONFIRMED: "Meldung nicht bestätigt",
  MAYHEM_MODE: "Mayhem-Modus",
  CURVE_NOT_DERIVED_FROM_MINT: "Kurve nicht aus Mint ableitbar",
  NEW_TOKEN_WITHOUT_BONDING_CURVE: "Neuer Token ohne Bonding Curve",
  FOREIGN_POOL: "Fremder Pool",
  PROVIDER_SCHEMA_DEVIATION: "Abweichendes Provider-Schema",
};

export function label(code: string | null | undefined): string {
  if (code === null || code === undefined || code === "") return "Unbekannt";
  return LABELS[code] ?? code;
}

const PRICE_SIDE: Record<string, string> = {
  REFERENCE_PRICE: "Referenzpreis",
  END_PRICE: "Endpreis",
};

// Exclusion reasons; price reasons are composed as <SIDE>_PRICE_<QUALITY>.
export function reasonLabel(code: string): string {
  const match = /^(REFERENCE_PRICE|END_PRICE)_(.+)$/.exec(code);
  if (match) return `${PRICE_SIDE[match[1]]} ${label(match[2]).toLowerCase()}`;
  return label(code);
}

export function signalTitle(code: string): string {
  return SIGNALS[code] ?? code;
}

// Evidence class of a value: drives the colour marker and its text label.
export type Evidence =
  "measured" | "derived" | "pending" | "missing" | "excluded" | "context";

export function valueClassEvidence(name: string): Evidence {
  if (name === "MEASURED") return "measured";
  if (name === "PENDING") return "pending";
  if (name === "MISSING") return "missing";
  if (name === "NOT_COMPARABLE" || name === "MEASURED_WITHOUT_DQ")
    return "excluded";
  return "context";
}

export function levelEvidence(level: SignalLevel): Evidence {
  if (level === "REVIEW") return "missing";
  if (level === "WATCH") return "pending";
  return "context";
}

export const EVIDENCE_LABEL: Record<Evidence, string> = {
  measured: "Gemessen",
  derived: "Abgeleitet",
  pending: "Ausstehend",
  missing: "Fehlend",
  excluded: "Nicht vergleichbar",
  context: "Kontext",
};

// --- formatting (German, Europe/Berlin) ----------------------------------------------------

const NUMBER = new Intl.NumberFormat("de-DE");
const DATE_TIME = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Europe/Berlin",
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});
const TIME = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Europe/Berlin",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

export function num(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "unbekannt";
  return NUMBER.format(value);
}

export function when(value: string | null | undefined): string {
  if (!value) return "unbekannt";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "unbekannt" : DATE_TIME.format(date);
}

export function clock(value: string | null | undefined): string {
  if (!value) return "unbekannt";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "unbekannt" : TIME.format(date);
}

export function percent(part: number, whole: number): string {
  if (!whole) return "–";
  return `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1 }).format((part / whole) * 100)} %`;
}

export function change(value: string | null | undefined): string {
  if (value === null || value === undefined) return "unbekannt";
  const number = Number(value);
  if (!Number.isFinite(number)) return "unbekannt";
  const formatted = new Intl.NumberFormat("de-DE", {
    maximumFractionDigits: 1,
    signDisplay: "exceptZero",
  }).format(number * 100);
  return `${formatted} %`;
}

export function duration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds))
    return "unbekannt";
  if (seconds < 60) return `${NUMBER.format(Math.round(seconds * 10) / 10)} s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.round((seconds % 3600) / 60);
  return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
}

export function windowLabel(seconds: number | string): string {
  const value = Number(seconds);
  if (value < 3600) return `${value / 60} min`;
  if (value < 86400) return `${value / 3600} h`;
  return `${value / 86400} d`;
}

export function short(value: string | null | undefined): string {
  if (!value) return "unbekannt";
  return value.length > 12 ? `${value.slice(0, 4)}…${value.slice(-4)}` : value;
}

export function runOptionLabel(run: RunCatalogEntry): string {
  const base = `${run.label} – ${when(run.started_at)} – ${num(run.launches)} Launches`;
  return run.schema_version && run.schema_version >= 4
    ? `${base} – Tiefenerhebung`
    : base;
}

// Fixed English notes of the wallet API, shown in German. A note that is not
// known here is shown as bounded plain text, never dropped.
const API_NOTES: [string, string][] = [
  [
    "WALLET_DATABASE_NOT_CONFIGURED",
    "Dieses Cockpit ist ohne Wallet-Datenbank gestartet. Wallet Intelligence zeigt Daten nur in einem Cockpit, das mit der Wallet-Datenbank verbunden ist (lokal das Wallet-Cockpit).",
  ],
  [
    "Wallet memory not configured",
    "Dieses Cockpit ist ohne Wallet-Datenbank gestartet.",
  ],
  [
    "A provider-claimed signer is not a verified creator",
    "Ein vom Provider gemeldeter Signierer ist kein verifizierter Ersteller; ein On-Chain-Erstellerfeld, das eine PDA ist, kann nicht signieren und belegt deshalb keine Wallet.",
  ],
  [
    "External claims; never converted",
    "Externe Behauptungen; sie werden nie zu Vorfällen oder Risikostufen.",
  ],
  [
    "UNKNOWN is not risk-free. CLEAN_HISTORY",
    "Unbekannt ist nicht risikofrei. „Unauffällige Historie“ heißt nur: im geprüften Umfang nichts gefunden. Keine Stufe ist eine Handelsfreigabe.",
  ],
  [
    "UNKNOWN is not risk-free; no level approves a trade.",
    "Unbekannt ist nicht risikofrei; keine Stufe ist eine Handelsfreigabe.",
  ],
  [
    "Eligible creators over all runs.",
    "Infrage kommende Ersteller über alle Läufe. Versucht: eine Anfrage wurde gestellt. Analysiert: die Historie wurde vollständig gelesen (eine vollständig gelesene leere Historie ist ein Ergebnis und wird getrennt gezählt). Teilweise: zum Teil gelesen, Arbeit offen. Ausstehend: noch keine Historie gelesen. Gestoppt: die letzte Auswahl der Wallet endete gestoppt; sie ist zugleich teilweise analysiert oder ausstehend. Verfolgte Geldgeber zählen unter „Adressen“.",
  ],
  [
    "SYNTHETIC fixture analyses",
    "Synthetische Fixture-Analysen; sie zählen nie als echte Abdeckung.",
  ],
  [
    "Only a provider billing record confirms billed credits",
    "Nur ein Abrechnungsnachweis des Providers bestätigt abgerechnete Credits; die Wallet-Datenbank hat keinen. Reservierte Credits sind eine Obergrenze, keine Rechnung.",
  ],
  [
    "A shared funder is a relation, not proof of common control.",
    "Ein gemeinsamer Geldgeber ist eine Beziehung, kein Beweis gemeinsamer Kontrolle.",
  ],
  [
    "A wallet not analysed has no funding evidence",
    "Eine nicht analysierte Wallet hat keinen Funding-Beleg in der Datenbank: Das ist fehlende Evidenz, kein Beleg dafür, dass es keinen Geldgeber gibt.",
  ],
  [
    "A connection to a flagged wallet is a relation",
    "Eine Verbindung zu einer markierten Wallet ist eine Beziehung, kein Betrugsbeweis. Ein gemeinsamer Geldgeber ist kein Beweis gemeinsamer Kontrolle.",
  ],
  [
    "Never analysed on chain: offline memory only.",
    "Nie on-chain analysiert: nur Offline-Datenbank.",
  ],
  [
    "FUNDING_EDGES:",
    "Finanzierungskanten: Der Import las keine Transferhistorie (kein getSignaturesForAddress / getTransaction); Kanten stammen nur aus der Wallet-Analyse.",
  ],
  [
    "TRADE_HISTORY:",
    "Handelshistorie: Das Ersteller-Register selbst enthält keine Trades; die beobachteten Trades stehen getrennt in den Trade-Aufzeichnungen (Trader-Wallets).",
  ],
  [
    "HOLDER_OWNERS:",
    "Halter-Eigentümer: Halterlesungen sind Aggregate; Eigentümeradressen wurden nicht gespeichert.",
  ],
  ["PUMPSWAP:", "PumpSwap: Pools nach der Migration werden nicht beobachtet."],
];

export function apiNote(value: unknown, max = 240): string {
  const text = typeof value === "string" ? value : "";
  const known = API_NOTES.find(([start]) => text.startsWith(start));
  if (known) return known[1];
  // A coded note ("CODE: explanation") keeps its German code label; the
  // English explanation is shown as the original, never silently as German.
  const coded = /^([A-Z][A-Z0-9_]{2,})(?:\s*[:(]\s*([\s\S]*))?$/.exec(text);
  if (coded && LABELS[coded[1]]) {
    const rest = (coded[2] ?? "").replace(/\)$/, "").trim();
    return rest
      ? `${LABELS[coded[1]]}. Originalhinweis (englisch): ${plain(rest, max)}`
      : LABELS[coded[1]];
  }
  if (!text) return plain(value, max);
  if (coded) return `Code der Schnittstelle: ${plain(value, max)}`;
  return `Hinweis der Schnittstelle (englisch, nicht übersetzt): ${plain(value, max)}`;
}

// German origin, statement limit and levels of each Rug Intelligence V1 rule.
// The API keeps them in English; an unknown rule shows the API text.
export const RULE_TEXT: Record<
  string,
  { origin: string; limit: string; levels: string }
> = {
  SERIAL_CREATOR: {
    origin:
      "Ersteller laut Create-Meldung des Providers (solana_provider_claims), gezählt über alle gespeicherten Launches",
    limit:
      "Launch-Dienste und Bots erstellen viele Tokens; wiederholtes Erstellen ist kein Fehlverhalten. Dieses Signal fordert allein nie eine Prüfung.",
    levels: "Beobachten ab 3 Launches",
  },
  LARGE_CREATOR_INITIAL_BUY: {
    origin:
      "initialBuy der Create-Meldung im Verhältnis zum on-chain gelesenen Mint-Angebot",
    limit:
      "Provider-Angabe in UI-Einheiten, nicht on-chain geprüft; sagt nichts über spätere Verkäufe.",
    levels: "Beobachten ab 20 % des Angebots, Prüfen ab 50 %",
  },
  HOLDER_CONCENTRATION: {
    origin:
      "Lesung getTokenLargestAccounts (HOLDERS-Snapshot), Bonding Curve ausgenommen",
    limit:
      "Nur die bis zu 20 größten Konten zu einem Zeitpunkt; Eigentümer (Pools, Programme, Dienste) werden nicht unterschieden; Halter ändern sich nach der Lesung.",
    levels: "Beobachten ab 30 % in den Top 10, Prüfen ab 50 %",
  },
  ACTIVE_AUTHORITY: {
    origin:
      "Lesung des Mint-Kontos (MINT-Snapshot): Mint- oder Freeze-Authority noch gesetzt",
    limit:
      "Eine Authority kann aus legitimen Gründen gesetzt sein; ihre Nutzung wird nicht beobachtet.",
    levels: "Prüfen",
  },
  RESTRICTIVE_EXTENSION: {
    origin:
      "Lesung des Mint-Kontos: einschränkende oder unbekannte Token-2022-Erweiterungen",
    limit:
      "Erweiterungen sind Fakten des Mints; ihre Wirkung auf Halter wird nicht bewertet.",
    levels: "Prüfen (einschränkend), Beobachten (unbekannt)",
  },
  PRICE_DROP_OBSERVED: {
    origin:
      "Vergleichbares Outcome-Fenster (solana_outcome_quality): Kursänderung auf der Kurve",
    limit:
      "Beobachteter Kurvenpreis, kein realisierbares Ergebnis; die Ursache eines Einbruchs ist unbekannt.",
    levels: "Beobachten ab −50 %, Prüfen ab −80 %",
  },
  SHARED_FUNDING_SOURCE: {
    origin:
      "Wallet-Datenbank: belegte Funding-Kanten (wi_edges) zum Ersteller dieses Launches von einer Quelle, die auch einen anderen Ersteller finanziert hat",
    limit:
      "Teilabdeckung: nur analysierte Wallets haben Kanten; Börsen und Dienste finanzieren viele Wallets. Eine fehlende Kante ist unbekannt, kein Beleg für Unabhängigkeit.",
    levels: "Beobachten ab 2 finanzierten Erstellern",
  },
  CLAIM_NOT_CONFIRMED: {
    origin:
      "Signatur-Finalität (solana_signature_finality) oder Kennzeichen „nicht on-chain bestätigt“",
    limit:
      "Datenqualität, kein Token-Verhalten: Eine verworfene oder unbestätigte Meldung kann ein Provider- oder Zeiteffekt sein.",
    levels: "Kontext",
  },
  MAYHEM_MODE: {
    origin: "Lesung des Bonding-Curve-Kontos (Launch-Qualität)",
    limit:
      "Ein Launch-Modus des Programms, kein Betrugshinweis; nur als Kontext gezeigt.",
    levels: "Kontext",
  },
  CURVE_NOT_DERIVED_FROM_MINT: {
    origin:
      "Abgelehnte Create-Meldungen (Laufstatistik, begrenzte Diagnoseproben)",
    limit:
      "Abgelehnt, nie als Launch gespeichert; die Ursache ist nicht bestimmt (Provider-Format, Programmvariante oder fehlerhafte Meldung).",
    levels: "Beobachten",
  },
  NEW_TOKEN_WITHOUT_BONDING_CURVE: {
    origin: "Abgelehnte Create-Meldungen ohne Bonding-Curve-Schlüssel",
    limit: "Eine Form der Provider-Meldung, kein Token-Verhalten.",
    levels: "Beobachten",
  },
  FOREIGN_POOL: {
    origin: "Meldungen für einen anderen Pool als pump.fun",
    limit: "Bewusst außerhalb des Umfangs; keine Aussage über diese Tokens.",
    levels: "Kontext",
  },
  PROVIDER_SCHEMA_DEVIATION: {
    origin: "Schema-Befunde je Lauf (solana_provider_schema_findings)",
    limit:
      "Eine Formatänderung des Providers (z. B. ein neues Feld), kein Token-Verhalten.",
    levels: "Kontext",
  },
};

export function ruleText(
  code: string,
  field: "origin" | "limit" | "levels",
  fallback: string,
): string {
  return RULE_TEXT[code]?.[field] ?? untrustedText(fallback, 400);
}

// Provider or API text as bounded plain text; a missing value reads
// "unbekannt", never an English placeholder.
export function plain(value: unknown, max = 64): string {
  if (value === null || value === undefined || value === "") return "unbekannt";
  return untrustedText(value, max);
}

// Why there is no live connection, in German.
export function connectionReason(reason: string | null): string {
  if (!reason) return "";
  if (reason === "NO_OBSERVER_RUN" || reason === "HEARTBEAT_STALE")
    return `${label(reason)}.`;
  if (reason.startsWith("WS_"))
    return `Stream-Zustand ${untrustedText(reason.slice(3), 32)}.`;
  return `Letzter Lauf beendet: ${label(reason)}.`;
}
