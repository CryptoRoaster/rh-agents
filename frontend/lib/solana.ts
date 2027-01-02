// Solana discovery cockpit: types, the read-only proxy boundary and pure helpers.
// Everything here describes observations. Nothing can trade, approve or sign.

export type DisplayMode = "FIXTURE" | "LIVE_OBSERVE" | "DISCONNECTED";
export type Phase = "BONDING_CURVE" | "CURVE_COMPLETE" | "MIGRATED";
export type Quality = "HIGH" | "MEDIUM" | "LOW" | "UNSCORED";
export type SortKey = "age" | "score";
export type Band = "LOW" | "MEDIUM" | "HIGH";
export const DIMENSIONS = [
  "GAP",
  "LIQUIDITY",
  "SPEED",
  "WHALES",
  "PULSE",
] as const;
export type Dimension = (typeof DIMENSIONS)[number];
export const PHASES: Phase[] = ["BONDING_CURVE", "CURVE_COMPLETE", "MIGRATED"];
export const QUALITIES: Quality[] = ["HIGH", "MEDIUM", "LOW", "UNSCORED"];
export type LaunchMode = "STANDARD" | "MAYHEM" | "UNKNOWN";
export const LAUNCH_MODES: LaunchMode[] = ["STANDARD", "MAYHEM", "UNKNOWN"];
export type PriceQuality =
  "VERIFIED" | "VIRTUAL_ADJUSTED" | "UNVERIFIED" | "UNKNOWN";
export const PRICE_QUALITIES: PriceQuality[] = [
  "VERIFIED",
  "VIRTUAL_ADJUSTED",
  "UNVERIFIED",
  "UNKNOWN",
];
export type LiquidityQuality = "REAL_RESERVES" | "CURVE_CLOSED" | "UNKNOWN";
export const OUTCOME_WINDOWS = [300, 900, 1800] as const;

// Data quality of one launch (rules dq-v1). Mode comes from the bonding-curve
// account; only real reserves are liquidity; the executable price is never
// assessed here.
export interface LaunchDataQuality {
  rules_version: string;
  launch_mode: LaunchMode;
  mode_basis: string;
  mode_evidence_at?: string | null;
  mode_evidence_slot?: number | null;
  mode_reads?: number;
  reserves: {
    real_quote_raw: string | null;
    real_token_raw: string | null;
    virtual_quote_raw: string | null;
    virtual_token_raw: string | null;
    quote_mint: string | null;
    quote_basis: string | null;
    evidence_at: string;
    evidence_slot: number | null;
    note: string;
  } | null;
  price_quality: PriceQuality;
  price_reasons: string[];
  liquidity_quality: LiquidityQuality;
  liquidity_reasons: string[];
  evidence_stale?: boolean;
  executable_price: { status: string; reason?: string };
  curve_reads?: number;
}

export interface OutcomeQuality {
  rules_version: string;
  window_seconds: number;
  status: string;
  launch_mode: LaunchMode;
  price_evidence: "SUFFICIENT" | "INSUFFICIENT" | "NOT_APPLICABLE";
  comparable: boolean;
  exclusion_reasons: string[];
  reference_price_quality: PriceQuality | null;
  end_price_quality: PriceQuality | null;
  reference_real_quote_raw: string | null;
  end_real_quote_raw: string | null;
  price_change: string | null;
  note: string;
}

export interface Distribution {
  count: number;
  min: string | null;
  p10: string | null;
  p25: string | null;
  median: string | null;
  p75: string | null;
  p90: string | null;
  max: string | null;
}

export interface OutcomeWindowStats {
  windows: number;
  by_status: Record<string, number>;
  measured: number;
  comparable: number;
  excluded: number;
  by_mode: Record<
    LaunchMode,
    {
      measured: number;
      sufficient_price_evidence: Distribution;
      insufficient_price_evidence: Distribution;
    }
  >;
  exclusion_reasons: Record<string, number>;
}

export interface DataQualityStatus {
  rules_version: string;
  available: boolean;
  launches: {
    by_mode?: Record<LaunchMode, number>;
    price_quality?: Record<PriceQuality, number>;
    liquidity_quality?: Record<LiquidityQuality, number>;
    rules_version?: string;
  };
  outcomes: Record<string, OutcomeWindowStats>;
  note: string;
}

export interface RejectedEvents {
  by_class: Record<string, number>;
  total: number;
  pda_check: string;
  samples:
    | { available: false; reason: string }
    | {
        available: true;
        by_class: Record<string, number>;
        latest: {
          event_class: string;
          received_at: string | null;
          payload_sha256: string;
          frame_bytes: number;
          sample: Record<string, unknown>;
          diagnosis: Record<string, unknown>;
        }[];
        bounds: Record<string, number> | null;
      };
  provider_schema_findings?: Record<string, Record<string, number>>;
  causes?: string;
}

export interface OutcomeRanking {
  now: string;
  window_seconds: number;
  ranking: (OutcomeQuality & {
    launch_id: string;
    mint: string | null;
    symbol: string | null;
  })[];
  ranking_basis: string;
  raw_observations: (OutcomeQuality & {
    launch_id: string;
    mint: string | null;
    symbol: string | null;
  })[];
  raw_total: number;
  statistics: OutcomeWindowStats | null;
  note: string;
}

export interface CreditReport {
  expected: number | null;
  expected_basis: string;
  reserved: number;
  reserved_basis: string;
  billed: number | null;
  billed_basis: string;
  billed_source?: string;
  dashboard_before?: number;
  dashboard_after?: number;
}

export interface DimensionScore {
  dimension: Dimension;
  band: Band | null;
  reason: string;
  status: string;
  points: number | null;
  inputs: Record<string, string>;
}

export interface Safety {
  status: string;
  trade_path: string;
  notes: string[];
}

export interface LaunchScore {
  scored_at: string | null;
  total: number | null;
  priority: string;
  coverage: string;
  dimensions: DimensionScore[];
  freshness_seconds: number;
  evidence_quality: Quality | null;
  quality_reasons: string[];
  unknown_reasons: Record<string, string>;
}

export interface DimensionCompleteness {
  known: Dimension[];
  unknown: Dimension[];
  known_count: number;
  of: number;
  complete: boolean;
}

export interface Launch {
  id: string;
  is_fixture: boolean;
  source: string;
  mint: string | null;
  curve_account: string;
  name: string | null;
  symbol: string | null;
  phase: Phase;
  discovered_at: string;
  created_at: string | null;
  created_at_basis: string | null;
  age_seconds: number;
  age_basis: string;
  detection_latency_ms: number | null;
  price: {
    quote_raw: string;
    base_raw: string;
    quote_mint: string;
    quote_per_base_unit: string;
    sol_per_token: string | null;
    basis?: string;
    quality?: PriceQuality;
    executable?: string;
  } | null;
  liquidity: {
    quote_raw: string;
    sol: string | null;
    basis?: string;
    quality?: LiquidityQuality;
  } | null;
  fdv: { quote_raw: string; sol: string | null; basis: string } | null;
  score: LaunchScore | null;
  evidence_quality: Quality;
  // Absent on an older API: read defensively.
  dimension_completeness?: DimensionCompleteness;
  discovery_basis?: "PROVIDER_CLAIM" | "ON_CHAIN_EVENT";
  verified_on_chain?: boolean;
  finality: string;
  flags: string[];
  missing_at_detection: string[];
  unknown_fields: string[];
  safety: Safety;
  // Added by the data-quality API (dq-v1); absent on an older API.
  launch_mode?: LaunchMode;
  price_quality?: PriceQuality;
  liquidity_quality?: LiquidityQuality;
  data_quality?: LaunchDataQuality;
}

export interface OutcomeMeasurement {
  reference_price: string | null;
  end_price: string | null;
  price_change: string | null;
  max_rise: string | null;
  max_drawdown: string | null;
  // null: trades were not observed at all (point-sample outcomes).
  trades: number | null;
  buys: number | null;
  sells: number | null;
  distinct_traders: number | null;
  score_start: number | null;
  score_end: number | null;
  reasons: string[];
}

export interface LaunchDetail extends Launch {
  timeline: {
    scored_at: string | null;
    total: number | null;
    priority: string;
    coverage: string;
    evidence_quality: Quality | null;
    bands: Record<string, Band | null>;
  }[];
  outcomes: {
    window_seconds: number;
    due_at: string | null;
    status: string;
    stored_status?: string;
    derived?: boolean;
    overdue?: boolean;
    derived_reasons?: string[];
    measured_at: string | null;
    measurement: OutcomeMeasurement | null;
    quality?: OutcomeQuality | null;
  }[];
  outcome_note: string;
  enrichment?: Enrichment;
  trades: {
    count: number;
    recent: {
      signature: string;
      slot: number;
      side: string;
      trader: string | null;
      base_raw: string;
      quote_raw: string | null;
      occurred_at: string | null;
    }[];
  };
  evidence: Record<string, string | number | null>;
}

export type Enrichment =
  | { available: false; reason: string }
  | {
      available: true;
      reads: number;
      latest: Record<
        string,
        {
          status: string;
          purpose: string;
          slot: number | null;
          read_at: string | null;
          provider: string;
          sampled: boolean;
          facts: Record<string, unknown>;
        }
      >;
    };

export type DataOrigin =
  "FIXTURE" | "LIVE" | "OFFLINE_REPLAY" | "MIXED" | "NONE";
export type Period = "DAY" | "MONTH" | "RUN";

export interface BudgetRow {
  provider: string;
  period: Period;
  period_start: string;
  credits_used: number;
  credits_limit: number | null;
  requests: number;
  requests_limit: number | null;
  http_attempts: number;
  ws_messages: number;
  ws_messages_limit: number | null;
  ws_bytes: number;
  ws_bytes_limit: number | null;
  reconnects: number;
  reconnects_limit: number | null;
  by_method: Record<string, number>;
  exhausted: string | null;
  updated_at: string | null;
  credits?: CreditReport;
}

export type Providers =
  | { available: false; reason: string }
  | {
      available: true;
      discovery: {
        provider: string | null;
        methods: string[];
        stated_commitment: string | null;
        claims_total: number;
        claims_last_hour: number;
        by_kind: Record<string, number>;
        note: string;
      };
      enrichment: {
        provider: string;
        reads_total: number;
        by_kind_status: Record<string, number>;
      };
      budgets: BudgetRow[];
    };

export interface DiscoveryRun {
  discovery_provider: string | null;
  enrichment_provider: string | null;
  claims: Record<string, unknown> | null;
  gaps: { started_at: string; ended_at: string; reason: string }[];
  helius_paused: string | null;
  enrichment: Record<string, unknown>[];
  coverage_note: string | null;
}

export interface LaunchPage {
  now: string;
  total: number;
  items: Launch[];
  sort: SortKey;
}

// One configured observation database in a multi-database cockpit, with its
// own newest run: a stopped run is history, never a running observer.
export interface StatusDatabase {
  name: string;
  role: "PRIMARY" | "EXTRA";
  schema_version: number;
  newest_run: {
    run_id: string;
    mode: string;
    started_at: string;
    stopped_at: string | null;
    stop_reason: string | null;
  } | null;
  connection: SolanaStatus["connection"];
}

export interface SolanaStatus {
  now: string;
  // Present only when the cockpit reads more than one database.
  status_scope?: string;
  databases?: StatusDatabase[];
  observer_now?: {
    state: "CONNECTED" | "NO_ACTIVE_OBSERVER";
    databases: string[];
    basis: string;
  };
  connection: {
    display_mode: DisplayMode;
    data_mode: "FIXTURE" | "LIVE_OBSERVE" | null;
    connected: boolean;
    reason: string | null;
    heartbeat_age_seconds?: number;
  };
  run: {
    run_id: string;
    mode: string;
    is_fixture: boolean;
    provider_host: string;
    program_id: string;
    commitment: string;
    started_at: string;
    heartbeat_at: string;
    stopped_at: string | null;
    stop_reason: string | null;
    ws_state: string;
    duration_seconds: number | null;
  } | null;
  budget: {
    rpc_requests: number | null;
    max_rpc_requests: number | null;
    http_attempts: number | null;
    max_http_attempts: number | null;
    retries: number | null;
    rate_limited: number | null;
    ws_messages: number | null;
    max_ws_messages: number | null;
    ws_bytes: number | null;
    max_ws_bytes: number | null;
    reconnects: number | null;
    max_reconnects: number | null;
    rpc_by_method: Record<string, number>;
    exhausted: string | null;
  };
  provider_errors: Record<string, number>;
  discovery: {
    launches_total: number;
    per_minute: number;
    per_hour: number;
    latency_ms: {
      measured: number;
      unknown: number;
      median: number | null;
      p90: number | null;
      window: string;
    };
    phases: Record<string, number>;
    sources: Record<string, number>;
    fixture_launches: number;
  };
  outcomes: Record<string, Record<string, number>>;
  outcome_note: string;
  safety: Safety;
  // Added by the cost-optimised discovery API; absent on an older API.
  outcomes_derived?: number;
  schema_version?: number;
  data_origin?: DataOrigin;
  finality_counts?: Record<string, number>;
  score_completeness?: {
    launches_by_known_dimensions: Record<string, number>;
    unscored: number;
    note: string;
  };
  providers?: Providers;
  discovery_run?: DiscoveryRun;
  data_quality?: DataQualityStatus;
  rejected_events?: RejectedEvents;
  provider_schema?: {
    findings: Record<string, Record<string, number>>;
    deviations: number;
    field_sets: number;
    schema_deviation_observed: boolean;
  } | null;
  window?: Record<string, string | number | null> | null;
}

// --- wallet intelligence (offline wallet memory, read-only) ----------------------

export type RiskLevel =
  | "UNKNOWN"
  | "CLEAN_HISTORY"
  | "WATCHLIST"
  | "SUSPICIOUS"
  | "LINKED_RISK"
  | "CONFIRMED_RUG";
export type AddressKind =
  "PROGRAM" | "TOKEN_MINT" | "CURVE_ACCOUNT" | "PDA" | "SIGNING_KEY";

export interface WalletSummary {
  available: boolean;
  reason?: string;
  rules_version?: string;
  wallets?: { total: number; by_kind: Record<string, number> };
  roles?: Record<string, number>;
  creators?: {
    verified_onchain: number;
    creator_field_is_pda: number;
    claimed_by_provider: number;
    provider_claim_only: number;
    repeat_verified: number;
    repeat_claimed: number;
    launches_claim_differs_from_onchain: number;
    claim_differs_by_creator_status?: Record<string, number>;
    note?: string;
  };
  launches?: {
    total: number;
    by_mode: Record<string, number>;
    by_creator_status: Record<string, number>;
    authority_read: number;
    holder_aggregates: number;
  };
  outcomes?: { windows: number; comparable: number };
  evidence?: {
    by_type: Record<string, number>;
    by_quality: Record<string, number>;
  };
  incidents?: {
    by_status: Record<string, number>;
    by_type: Record<string, number>;
  };
  external_labels?: {
    by_label: Record<string, number>;
    verification: string;
    note: string;
  };
  risk_levels?: Record<string, number>;
  risk_note?: string;
  service_wallets?: number;
  funding_edges?: { real: number; fixture: number };
  missing_evidence?: string[];
  sources?: {
    source_key: string;
    kind: string;
    label: string;
    license: string | null;
    is_fixture: boolean;
  }[];
}

export interface WalletRow {
  address: string;
  address_kind: AddressKind;
  roles: string[];
  creator_launches: number;
  claimed_launches: number;
  verification: string;
  first_seen_at: string | null;
  last_seen_at: string | null;
  last_verified_slot: number | null;
  last_analyzed_at: string | null;
  risk_level: RiskLevel;
  is_fixture: boolean;
  // Coverage of the wallet's funding-history checkpoint; null without one.
  // Absent from older APIs.
  history_coverage?: string | null;
  history_coverage_fixture?: boolean | null;
}

export interface WalletPage {
  items: WalletRow[];
  limit: number;
  offset: number;
  has_more: boolean;
}

export interface WalletEdge {
  id: string;
  source: string;
  target: string;
  relation: string;
  asset: string | null;
  amount_raw: string | null;
  signature: string | null;
  slot: number | null;
  occurred_at: string | null;
  finality: string;
  evidence_quality: string;
  is_fixture: boolean;
}

export interface WalletLaunch {
  mint: string;
  curve_account: string | null;
  launch_signature: string | null;
  launched_at: string | null;
  launch_mode: LaunchMode;
  price_quality: string;
  liquidity_quality: string;
  creator_status: string;
  relation:
    | "ONCHAIN_CREATOR"
    | "ONCHAIN_CREATOR_FIELD_DISPUTED"
    | "PROVIDER_CLAIMED_SIGNER";
  creator_claimed: string | null;
  creator_onchain: string | null;
  authority_status: string;
  mint_authority: string | null;
  freeze_authority: string | null;
  outcomes: {
    window_seconds: number;
    stored_status: string;
    comparable: boolean;
    price_change: string | null;
  }[];
  is_fixture: boolean;
}

export interface WalletDetail {
  address: string;
  as_of: string | null;
  address_kind: AddressKind;
  verification: string;
  first_seen_at: string | null;
  last_seen_at: string | null;
  last_verified_slot: number | null;
  last_analyzed_at: string | null;
  analysis_note: string | null;
  roles: {
    role: string;
    launch_mint: string | null;
    verification: string;
    known_at: string | null;
  }[];
  roles_truncated: boolean;
  launches: WalletLaunch[];
  launches_truncated: boolean;
  launch_modes: Record<string, number>;
  evidence: {
    id: string;
    type: string;
    provider: string | null;
    launch_mint: string | null;
    known_at: string | null;
    slot: number | null;
    signature: string | null;
    finality: string;
    verification: string;
    quality: string;
    status_history: { status: string; reason: string }[];
    is_fixture: boolean;
  }[];
  evidence_truncated: boolean;
  reputation: {
    current: RiskLevel;
    note: string;
    history: {
      id: string;
      kind: string;
      level: RiskLevel;
      rationale: string;
      confidence: string;
      assessed_at: string | null;
      rules_version: string;
      supersedes_id: string | null;
    }[];
  };
  incidents: {
    id: string;
    incident_type: string;
    status: string;
    role: string;
    summary: string;
    is_fixture: boolean;
  }[];
  service_labels: {
    service_kind: string;
    label: string;
    verification: string;
  }[];
  service_roles?: {
    id: string;
    service_kind: string;
    label: string;
    origin: string;
    verification: string;
    status: string;
    in_force: boolean;
    valid_from: string;
    valid_until: string | null;
    is_fixture: boolean;
  }[];
  external_labels: {
    label: string;
    source_key: string;
    verification: string;
  }[];
  connections: {
    edges: WalletEdge[];
    truncated: boolean;
    funding_evidence: "PRESENT" | "NONE";
    note: string | null;
  };
}

export interface WalletGraph {
  root: string;
  depth: number;
  nodes: {
    address: string;
    depth: number;
    service: boolean;
    expanded: boolean;
  }[];
  edges: WalletEdge[];
  truncated: boolean;
  truncation_reasons: string[];
  note?: string;
}

// --- wallet analysis (incremental funding analysis, read-only) ------------------

export type HistoryCoverage =
  | "HISTORY_COMPLETE"
  | "HISTORY_PARTIAL"
  | "HISTORY_TRUNCATED"
  | "HISTORY_UNAVAILABLE"
  | "ANALYSIS_PENDING"
  | "ANALYSIS_BUDGET_EXHAUSTED";

export interface PilotProjection {
  wallets_requested: number;
  profile: string;
  primaries: number;
  funders_expected: number;
  requests_expected: number;
  expected_credits: {
    if_signatures_bill_1: number;
    if_signatures_bill_10: number;
    basis: string;
  };
  reserved_credits_expected: number;
  hard_maximum: { reserved_credits: number; requests: number; wallets: number };
  fits_wallet_intel_day_share: boolean;
  discovery_room_left_today: number;
}

/** Progress over the eligible creators (all runs, real memory). */
export interface AnalysisProgress {
  scope?: string;
  eligible?: number;
  selected: number;
  attempted: number;
  /** History read completely (an empty history read completely included). */
  analysed: number;
  analysed_empty_history: number;
  /** History read in part; disjoint from analysed. */
  partially_analysed: number;
  stopped: number;
  /** No history read yet. */
  pending: number;
  unavailable: number;
  budget_exhausted: number;
  note: string;
}

/** Every real address with an analysis: creators and followed funders. */
export interface AnalysisAddresses {
  scope?: string;
  attempted: number;
  analysed: number;
  analysed_empty_history: number;
  partially_analysed: number;
  funders_followed: number;
}

/** A run's summary as the API shows it (version 1 runs are marked legacy). */
export interface AnalysisRunSummary {
  summary_version?: number;
  planned?: number;
  attempted?: number;
  analysed?: number;
  partially_analysed?: number;
  not_reached?: number;
  /** Set when an older summary is shown recounted (1 or 2). */
  recounted_from?: number;
  legacy_note?: string;
}

function count(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value)
    ? String(Math.trunc(value))
    : "?";
}

/**
 * "planned 25 · attempted 5 · analysed 0 · partially 5 · not reached 21" for
 * a run. Analysed means a history read completely; older summaries are shown
 * recounted by the API and say so.
 */
export function analysisRunCounts(summary: AnalysisRunSummary): string {
  let text = `planned ${count(summary.planned)} · attempted ${count(
    summary.attempted,
  )} · analysed ${count(summary.analysed)}`;
  if (summary.partially_analysed !== undefined)
    text += ` · partially ${count(summary.partially_analysed)}`;
  if (summary.not_reached !== undefined)
    text += ` · not reached ${count(summary.not_reached)}`;
  if (summary.summary_version === 3) return text;
  if (summary.summary_version === 2 || summary.recounted_from === 2)
    return `${text} (summary v2, recounted)`;
  return `${text} (legacy summary)`;
}

export interface WalletAnalysis {
  available?: boolean;
  reason?: string;
  eligible_creators: number;
  analysed: number;
  analysed_eligible: number;
  not_analysed: number;
  partially_analysed: number;
  partially_analysed_eligible?: number;
  progress?: AnalysisProgress;
  addresses?: AnalysisAddresses;
  coverage: Record<string, number>;
  queue: Record<string, number>;
  transactions_cached: number;
  transactions_fetched: number;
  cache_hits: number;
  fixture?: {
    analysed: number;
    partially_analysed?: number;
    coverage: Record<string, number>;
    transactions_cached: number;
    transactions_fetched: number;
    cache_hits: number;
    note: string;
  };
  provider_spend: Record<
    string,
    { requests: number; expected_credits: number; reserved_credits: number }
  >;
  billed_credits: string;
  billed_note: string;
  funding_edges: { real: number; fixture: number };
  known_funders: number;
  outgoing_transfers: number;
  shared_funding_sources: {
    count: number;
    services_excluded: number;
    truncated: boolean;
    note: string;
  };
  open_work: {
    queued: number;
    pending_transactions: number;
    partial_histories: number;
  };
  repeat_creators: number;
  service_wallets: number;
  runs: {
    run_id: string;
    profile: string;
    status: string;
    stop_reason: string | null;
    started_at: string | null;
    finished_at: string | null;
    summary?: AnalysisRunSummary | null;
    is_fixture: boolean;
  }[];
  cost_model?: PilotProjection[];
  budget_ledger?: { connected: boolean; reason: string };
  note: string;
}

export interface AnalysisQueuePage {
  total: number;
  limit: number;
  offset: number;
  items: {
    batch_id: string;
    address: string;
    priority: number;
    reasons: string[];
    comparison_sample: boolean;
    state: string;
    note: string | null;
    enqueued_at: string | null;
  }[];
}

export interface FundingEdge {
  direction: "incoming" | "outgoing";
  source: string;
  target: string;
  counterparty: string;
  relation: string;
  asset: string | null;
  amount_raw: string | null;
  signature: string | null;
  slot: number | null;
  occurred_at: string | null;
  finality: string;
  evidence_quality: string;
  counterparty_service: boolean;
  counterparty_risk: RiskLevel | null;
  is_fixture: boolean;
}

export interface WalletFunding {
  address: string;
  as_of: string | null;
  checkpoint: {
    profile: string;
    hop: number;
    analysed_at: string | null;
    coverage: HistoryCoverage;
    reached_start: boolean;
    signatures_seen: number;
    pending_transactions: number;
    transactions_fetched: number;
    cache_hits: number;
    gaps: number;
    requests: number;
    credits_reserved: number;
    credits_expected: number;
    is_fixture: boolean;
  } | null;
  // The earliest listed transaction's deposit into the empty wallet: the
  // strongest statement an RPC history supports. Never the original funding.
  first_listed_funding: {
    status:
      | "EARLIEST_LISTED_FUNDING"
      | "NOT_IN_FIRST_TRANSACTION"
      | "FIRST_TRANSACTION_EVIDENCE_WITHDRAWN"
      | "UNKNOWN";
    funder: string | null;
    signature: string | null;
    kind: "DEPOSIT_AT_ZERO_BALANCE" | null;
  };
  // An exhausted listing is not a wallet's whole life: always NOT_VERIFIED.
  original_funding: { status: "NOT_VERIFIED"; reason: string };
  earliest_observed_inflow: {
    source: string;
    relation: string;
    signature: string | null;
    slot: number | null;
    occurred_at: string | null;
    basis: string;
  } | null;
  zero_balance_deposits: number;
  incoming: FundingEdge[];
  outgoing: FundingEdge[];
  timeline: FundingEdge[];
  truncated: boolean;
  withdrawn_edges: number;
  proofs: {
    signature: string | null;
    slot: number | null;
    finality: string;
    quality: string;
    verification: string;
    is_fixture: boolean;
  }[];
  unknown_reasons: string[];
  note: string;
}

export function coverageTone(coverage: string | undefined): Tone {
  if (coverage === "HISTORY_COMPLETE") return "blue";
  if (coverage === "HISTORY_PARTIAL" || coverage === "HISTORY_TRUNCATED")
    return "orange";
  if (coverage === "ANALYSIS_BUDGET_EXHAUSTED") return "purple";
  return "slate";
}

export function analysisQueuePath(offset: number): string {
  const query = new URLSearchParams({ limit: "25", offset: String(offset) });
  return `wallets/analysis/queue?${query}`;
}

const BASE58 = "[1-9A-HJ-NP-Za-km-z]{32,44}";

export function isSolanaAddress(value: string): boolean {
  return new RegExp(`^${BASE58}$`).test(value);
}

export function walletsPath(creatorsOnly: boolean, offset: number): string {
  const query = new URLSearchParams({
    creators_only: String(creatorsOnly),
    limit: "25",
    offset: String(offset),
  });
  return `wallets?${query}`;
}

export function riskTone(level: RiskLevel | undefined): Tone {
  if (level === "CONFIRMED_RUG") return "red";
  if (level === "SUSPICIOUS" || level === "LINKED_RISK") return "orange";
  if (level === "WATCHLIST") return "purple";
  if (level === "CLEAN_HISTORY") return "blue";
  return "slate";
}

// --- the proxy boundary ------------------------------------------------------

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const ALLOWED = [
  /^status$/,
  /^launches$/,
  new RegExp(`^launches/${UUID}$`),
  new RegExp(`^launches/${UUID}/depth$`),
  /^outcomes$/,
  /^wallets$/,
  /^wallets\/summary$/,
  /^wallets\/analysis$/,
  /^wallets\/analysis\/queue$/,
  new RegExp(`^wallets/${BASE58}$`),
  new RegExp(`^wallets/${BASE58}/graph$`),
  new RegExp(`^wallets/${BASE58}/funding$`),
  // Observed curve trades (wallet schema v4).
  /^wallets\/trades\/summary$/,
  new RegExp(`^wallets/${BASE58}/trades$`),
  // The continuous trade history enrichment (wallet schema v5, read-only status).
  /^wallets\/enrichment$/,
  // The optimisation (wallet schema v6): every trader, paged; live measurement.
  /^wallets\/enrichment\/measurement$/,
  /^wallets\/trades\/wallets$/,
  /^wallets\/operation$/,
  /^wallets\/system$/,
  // The wallet intelligence analytics (wallet schema v10, persisted, read only).
  /^wallets\/intelligence$/,
  /^wallets\/intelligence\/(ranking|compare|relations|validation|contract|costs)$/,
  new RegExp(`^wallets/intelligence/wallet/${BASE58}$`),
  // The strategy research (wallet schema v11, persisted, read only).
  /^strategy-research$/,
  /^strategy-research\/(sensitivity|patterns|validation|methodology|signals|wallets)$/,
  /^strategy-research\/(exits|exits\/cases|quality|costs)$/,
  /^strategy-research\/strategy\/[A-Z]$/,
  /^strategy-research\/signal\/[0-9a-f]{64}$/,
  new RegExp(`^strategy-research/wallet/${BASE58}$`),
  // The Signal Intelligence (its own store, read only).
  /^signal-intelligence$/,
  /^signal-intelligence\/(signals|radar|pipeline|rejected|performance|research|methodology)$/,
  /^signal-intelligence\/signals\/[0-9a-f]{64}(\/scenario)?$/,
  // The Market Intelligence (its own schema, stored evaluations, read only).
  /^market-intelligence$/,
  /^market-intelligence\/(markets|map|methodology|segments|efficiency)$/,
  new RegExp(`^market-intelligence/market/${BASE58}$`),
  new RegExp(`^market-intelligence/market/${BASE58}/(series|wallets)$`),
  // The hub over all of them (reads what the others stored, read only).
  /^intelligence$/,
  /^intelligence\/(inflow|activity|agents|quality|latency|efficiency|forward|operations|groups|markets)$/,
  new RegExp(`^intelligence/(market|wallet)/${BASE58}$`),
  /^wallet-incidents$/,
  // Per-run intelligence views (read-only).
  /^runs$/,
  /^overview$/,
  /^quality$/,
  /^rug$/,
  /^monitoring$/,
  /^collection-plan$/,
  /^budget$/,
  // The depth collection of one run (schema 4, LIVE04).
  /^depth$/,
  // Paper trading of the stream paper pilots (their own run directories).
  /^paper-trading$/,
  /^paper-trading\/stream-paper-pilot-[0-9]{2,3}$/,
  // The continuous paper series (controller status, windows, books across them).
  /^paper-series$/,
];
const QUERY: Record<string, RegExp> = {
  sort: /^(age|score)$/,
  phase: /^(BONDING_CURVE|CURVE_COMPLETE|MIGRATED)$/,
  quality: /^(HIGH|MEDIUM|LOW|UNSCORED)$/,
  mode: /^(STANDARD|MAYHEM|UNKNOWN)$/,
  price_quality: /^(VERIFIED|VIRTUAL_ADJUSTED|UNVERIFIED|UNKNOWN)$/,
  window_seconds: /^(300|900|1800|3600|21600|86400|259200)$/,
  creators_only: /^(true|false)$/,
  role: /^(CURVE_CREATOR|EVENT_CREATOR|CREATE_SIGNER_CLAIMED|TRADER|MINT_AUTHORITY|FREEZE_AUTHORITY|FUNDER|FUNDED|INCIDENT_PARTICIPANT)$/,
  kind: /^(PROGRAM|TOKEN_MINT|CURVE_ACCOUNT|PDA|SIGNING_KEY)$/,
  status:
    /^(REPORTED_EXTERNAL|UNDER_REVIEW|SUSPECTED|CONFIRMED_RUG|REJECTED|UNKNOWN)$/,
  depth: /^[12]$/,
  direction: /^(in|out|both)$/,
  as_of:
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$/,
  limit: /^\d{1,3}$/,
  offset: /^\d{1,6}$/,
  run: new RegExp(`^(all|${UUID})$`),
  search: /^[\p{L}\p{N} ._-]{1,64}$/u,
  level: /^(REVIEW|WATCH|CONTEXT)$/,
  // The trader table (own names: the values differ from the launch filters).
  q: /^[1-9A-HJ-NP-Za-km-z]{1,44}$/,
  trader_sort:
    /^(trades|activity|pnl|hit_rate|coverage|mints|closed|discovered)$/,
  trader_quality:
    /^(ALL|SUFFICIENT|EVALUABLE|INSUFFICIENT|HISTORY_COMPLETE|SELLS_WITHOUT_BUY|OPEN_POSITIONS|ENRICHED)$/,
  trader_role: /^(ALL|REGISTERED|NOT_REGISTERED|BOT_LIKE|SELECTED)$/,
  trader_status:
    /^(ALL|NEW|RECURRING|IN_ANALYSIS|PENDING|SUFFICIENT|INCOMPLETE|BOT_LIKE|ACTIVE|ANALYSED|REFRESH_DUE)$/,
  order: /^(asc|desc)$/,
  // The analytics ranking (own names, validated against the server's lists).
  view: /^(all|qualified|economic|consistent|reproducible|post_check|early|active|new|risk|groups|needs_analysis)$/,
  state:
    /^(ALL|NEW|PRELIMINARY|WATCHLIST|DEEP_ANALYSIS|QUALIFIED|VALIDATION_PENDING|VALIDATED|DETERIORATING|INACTIVE|INSUFFICIENT_DATA)$/,
  profile:
    /^(ALL|EARLY_LAUNCH|POST_CHECK_ENTRY|MOMENTUM|BREAKOUT|PULLBACK|SCALPING|STAGED_ENTRY|LONGER_HOLD|CREATOR_RELATED|AUTOMATED_PATTERN)$/,
  min_closed: /^\d{1,5}$/,
  rank_sort:
    /^(ci_low|net_closed|net_realized|roi|hit_rate|profit_factor|max_drawdown|closed|mints|hold|entry_age|without_top1|repro_30|last_trade|trades)$/,
  addresses: /^[1-9A-HJ-NP-Za-km-z]{32,44}(,[1-9A-HJ-NP-Za-km-z]{32,44}){0,4}$/,
};

// The strategy research has its own value lists for names the launch and trader
// views use differently (phase, quality, profile): a dropped filter would show
// figures the page does not ask for.
const RESEARCH_QUERY: Record<string, RegExp> = {
  period: /^(24h|7d|14d|30d|90d|all)$/,
  delay: /^(5|15|30|60|120)$/,
  size: /^0\.(01|05|1|10|25|5|50)$/,
  cost: /^(none|standard|stress)$/,
  exit: /^(T30|T60|T120|T300|RISK|STAGED|TRAIL|FADE|CREATOR|WALLET)$/,
  security: /^(proven|theoretical)$/,
  sample: /^(all|common|complete)$/,
  phase: /^(all|dev|forward)$/,
  quality: /^(all|linked)$/,
  profile:
    /^(any|EARLY_LAUNCH|POST_CHECK_ENTRY|MOMENTUM|BREAKOUT|PULLBACK|SCALPING|STAGED_ENTRY|LONGER_HOLD|CREATOR_RELATED|AUTOMATED_PATTERN)$/,
  age: /^(any|lt5m|5to60m|gt60m|unknown)$/,
  liquidity: /^(any|lt5|5to20|gt20)$/,
  market_phase: /^(any|EARLY_CURVE|MID_CURVE|LATE_CURVE)$/,
  variant: /^[A-Z0-9_]{1,24}$/,
  family: /^[A-Z]{3,8}$/,
  market: /^(any|curve|migrated)$/,
  evidence: /^(any|trades|states)$/,
  pick: /^[A-Z0-9_]{1,12}(,[A-Z0-9_]{1,12}){0,3}$/,
  show: /^(all|counted|excluded|open|unknown)$/,
  token: /^[1-9A-HJ-NP-Za-km-z]{1,44}$/,
  lead: /^[1-9A-HJ-NP-Za-km-z]{1,44}$/,
  limit: /^\d{1,3}$/,
  offset: /^\d{1,6}$/,
};

const TIMESTAMP =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$/;
const SIGNAL_QUERY: Record<string, RegExp> = {
  // A token may be called anything; the backend compares it as plain text.
  q: /^[^\p{C}]{1,60}$/u,
  stage: /^[A-Z_]{1,30}$/,
  strategy: /^[A-E]$/,
  column: /^(WATCH|REVIEW|SIGNAL|OPEN|CLOSED|REJECTED)$/,
  state: /^[A-Z_]{1,30}$/,
  market_class: /^[A-Z_]{1,30}$/,
  phase: /^[A-Z_]{1,30}$/,
  priority: /^(HIGH|MEDIUM|LOW)$/,
  security: /^[A-Z_]{1,30}$/,
  quality: /^[A-Z_]{1,30}$/,
  sample: /^(DEVELOPMENT|FORWARD)$/,
  reason: /^[a-z_]{1,30}$/,
  rejection: /^[A-Z_]{1,30}$/,
  wallet: new RegExp(`^${BASE58}$`),
  mints: /^([1-9A-HJ-NP-Za-km-z]{32,44}(,[1-9A-HJ-NP-Za-km-z]{32,44}){0,99})?$/,
  since: TIMESTAMP,
  until: TIMESTAMP,
  sort: /^(signal_at|priority|score|groups|expected|expected_low|valid_until|symbol|strategy|state|security)$/,
  descending: /^(true|false)$/,
  limit: /^\d{1,3}$/,
  offset: /^\d{1,7}$/,
  period: /^(24h|7d|30d|90d|all|custom)$/,
  delay: /^\d{1,3}$/,
  size: /^\d{7,10}$/,
  cost: /^(none|standard|stress|adverse)$/,
  exit: /^[A-Z0-9]{2,12}$/,
};

// The market screener: again its own value lists under names others use too.
const MARKET_QUERY: Record<string, RegExp> = {
  q: /^[\p{L}\p{N} $._-]{1,60}$/u,
  quick:
    /^(all|older_liquid|steady|persistent|established|volume_spike|rediscovered|sample)$/,
  scope: /^(observed|all)$/,
  age: /^(all|lt15m|15to60m|1to6h|6to24h|1to7d|7to30d|30to90d|gt90d|ge24h|ge7d|unknown)$/,
  liquidity:
    /^(all|lt10k|10to25k|25to50k|50to100k|100to250k|250kto1m|gt1m|ge100k|ge250k|sol1|sol10|sol50|sol100|unknown)$/,
  volume: /^(all|v10k|v50k|v250k|sol1|sol10|sol50|sol100|unknown)$/,
  activity_1h: /^(all|a10|a6|a1|s10|s6|unknown)$/,
  activity_24h: /^(all|a20|a12|a1)$/,
  activity_7d: /^(all|a6|a3|a1)$/,
  venue: /^(all|CURVE|PUMP_AMM|OTHER)$/,
  check: /^(all|PASSED|EXPIRED|OPEN|WARNING)$/,
  priority: /^(all|high|medium|low)$/,
  known_wallets: /^(all|w1|w3)$/,
  quality: /^(all|GOOD|PARTIAL|THIN|NONE)$/,
  stage:
    /^(all|INDEXED|SCREENED|WATCHLIST|DEEP_WATCH|COOLDOWN|REDISCOVERY|ARCHIVED)$/,
  wallet: /^[1-9A-HJ-NP-Za-km-z]{32,44}$/,
  mints:
    /^([1-9A-HJ-NP-Za-km-z]{32,44}(,[1-9A-HJ-NP-Za-km-z]{32,44}){0,199})?$/,
  market_sort:
    /^(score|symbol|age|liquidity|liquidity_quote|volume_1h|volume_24h|change|active_1h|active_24h|seen_active|wallets|observed|security)$/,
  order: /^(asc|desc)$/,
  unit: /^(usd|sol)$/,
  basis: /^(now|seen)$/,
  period: /^(1h|6h|24h|7d|30d)$/,
  anchor: /^(now|seen)$/,
  limit: /^\d{1,3}$/,
  offset: /^\d{1,7}$/,
};

const HUB_QUERY: Record<string, RegExp> = {
  hours: /^(1|2|6|24|168|720)$/,
  kind: /^(market|wallet|signal)$/,
  before: TIMESTAMP,
  skip: /^\d{1,5}$/,
  filter: /^(all|persistent|liquid|open)$/,
  // A token may be called anything; the backend compares it as plain text.
  q: /^[^\p{C}]{1,60}$/u,
  sort: /^(signals|newest|score|wallets)$/,
  limit: /^\d{1,3}$/,
  offset: /^\d{1,6}$/,
};

// Read-only boundary: GET only (the route exports nothing else), a fixed path
// allowlist, validated query values, loopback-style base URL without credentials.
export function solanaTarget(
  path: string[],
  search: URLSearchParams,
  baseUrl: string = process.env.SOLANA_API_BASE_URL ?? "http://127.0.0.1:8100",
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
  const url = new URL(`/api/solana/${joined}`, base);
  const signals = joined.startsWith("signal-intelligence");
  const hub = /^intelligence(\/|$)/.test(joined);
  const rules = signals
    ? SIGNAL_QUERY
    : hub
      ? HUB_QUERY
      : joined.startsWith("strategy-research")
        ? RESEARCH_QUERY
        : joined.startsWith("market-intelligence")
          ? MARKET_QUERY
          : QUERY;
  for (const [key, value] of search) {
    const rule = rules[key];
    if (rule && rule.test(value)) url.searchParams.set(key, value);
    // A dropped filter would show signals the page did not ask for.
    else if (signals || hub) return null;
  }
  return url;
}

const underway = new Map<string, Promise<unknown>>();

/** Reads one route. Parts of a page that ask the same at the same time share the
 *  answer; a finished one is never kept, so the next question reads again. */
export function readSolana<T>(path: string): Promise<T> {
  const running = underway.get(path);
  if (running) return running as Promise<T>;
  const read = (async () => {
    const response = await fetch(`/api/solana/${path}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return (await response.json()) as T;
  })().finally(() => {
    if (underway.get(path) === read) underway.delete(path);
  });
  underway.set(path, read);
  return read;
}

export function launchesPath(
  sort: SortKey,
  phase: Phase | null,
  quality: Quality | null,
  mode: LaunchMode | null = null,
  priceQuality: PriceQuality | null = null,
): string {
  const query = new URLSearchParams({ sort, limit: "200" });
  if (phase) query.set("phase", phase);
  if (quality) query.set("quality", quality);
  if (mode) query.set("mode", mode);
  if (priceQuality) query.set("price_quality", priceQuality);
  return `launches?${query}`;
}

export function outcomesPath(windowSeconds: number): string {
  return `outcomes?${new URLSearchParams({ window_seconds: String(windowSeconds), limit: "50" })}`;
}

// --- presentation helpers -------------------------------------------------------

export type Tone =
  "blue" | "green" | "red" | "orange" | "purple" | "cyan" | "pink" | "slate";

export function modeTone(mode: DisplayMode): Tone {
  if (mode === "LIVE_OBSERVE") return "green";
  if (mode === "FIXTURE") return "purple";
  return "red";
}

export function modeLabel(mode: DisplayMode): string {
  if (mode === "LIVE_OBSERVE") return "LIVE OBSERVE";
  return mode;
}

export function originLabel(origin: DataOrigin | undefined): string {
  if (origin === "OFFLINE_REPLAY") return "OFFLINE REPLAY";
  if (origin === "LIVE") return "LIVE DATA";
  if (origin === "FIXTURE") return "FIXTURE DATA";
  if (origin === "MIXED") return "MIXED ORIGINS";
  return "NO DATA";
}

export function originTone(origin: DataOrigin | undefined): Tone {
  if (origin === "LIVE") return "green";
  if (origin === "FIXTURE") return "purple";
  if (origin === "OFFLINE_REPLAY") return "cyan";
  if (origin === "MIXED") return "red";
  return "slate";
}

// The current day, month and run rows of each provider (newest first per period).
export function budgetsByProvider(
  rows: BudgetRow[],
): Record<string, Partial<Record<Period, BudgetRow>>> {
  const result: Record<string, Partial<Record<Period, BudgetRow>>> = {};
  const sorted = [...rows].sort((a, b) =>
    b.period_start.localeCompare(a.period_start),
  );
  for (const row of sorted) {
    const periods = (result[row.provider] ??= {});
    if (!periods[row.period]) periods[row.period] = row;
  }
  return result;
}

// "3 / 5" known dimensions, or UNKNOWN when the API does not say.
export function completenessLabel(
  value: DimensionCompleteness | undefined,
): string {
  if (!value) return "UNKNOWN";
  return `${value.known_count}/${value.of}`;
}

export function qualityTone(quality: Quality | null): Tone {
  if (quality === "HIGH") return "green";
  if (quality === "MEDIUM") return "orange";
  if (quality === "LOW") return "red";
  return "slate";
}

export function launchModeTone(mode: LaunchMode | undefined): Tone {
  if (mode === "STANDARD") return "cyan";
  if (mode === "MAYHEM") return "pink";
  return "slate";
}

export function priceQualityTone(quality: PriceQuality | undefined): Tone {
  if (quality === "VERIFIED") return "green";
  if (quality === "VIRTUAL_ADJUSTED") return "orange";
  if (quality === "UNVERIFIED") return "slate";
  return "slate";
}

// EXPECTED (cost model), RESERVED (budget ledger) and BILLED (provider record
// only): BILLED is never filled in from a model.
export function creditLabel(credits: CreditReport | undefined): string {
  if (!credits) return "credits: reserved only (older API)";
  const expected = credits.expected ?? "UNKNOWN";
  const billed =
    credits.billed === null ? "not confirmed by provider" : credits.billed;
  return `expected ${expected} · reserved ${credits.reserved} · billed ${billed}`;
}

// Provider text (names, symbols, URIs, sample values) is untrusted: shown as
// plain text only, control characters replaced, length bounded. React escapes
// it; it is never markup and never a followed link.
export function untrustedText(value: unknown, max = 64): string {
  if (value === null || value === undefined) return "UNKNOWN";
  const text = String(value).replace(
    /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2028\u2029\u2060-\u2064\u2066-\u2069\ufeff\u061c\u180e]/g,
    "?",
  );
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

export function bandTone(band: Band | null): Tone {
  if (band === "HIGH") return "green";
  if (band === "MEDIUM") return "orange";
  if (band === "LOW") return "red";
  return "slate";
}

export function formatAge(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "UNKNOWN";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  const hours = Math.floor(seconds / 3600);
  if (hours < 48) return `${hours}h ${Math.floor((seconds % 3600) / 60)}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

export function formatWindow(seconds: number): string {
  if (seconds < 3600) return `${seconds / 60} min`;
  return `${seconds / 3600} h`;
}

export function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "UNKNOWN";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

export function formatSol(value: string | null | undefined): string {
  if (value === null || value === undefined) return "UNKNOWN";
  const number = Number(value);
  if (!Number.isFinite(number)) return "UNKNOWN";
  if (number !== 0 && Math.abs(number) < 0.0001) return `${value} SOL`;
  return `${number.toLocaleString("en-US", { maximumFractionDigits: 4 })} SOL`;
}

export function formatRatio(value: string | null | undefined): string {
  if (value === null || value === undefined) return "UNKNOWN";
  const number = Number(value) * 100;
  const sign = number > 0 ? "+" : "";
  return `${sign}${number.toFixed(1)}%`;
}

export function formatBytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "UNKNOWN";
  if (value < 1024) return `${value} B`;
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KiB`;
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MiB`;
  return `${(value / 1024 ** 3).toFixed(2)} GiB`;
}

export function usage(
  used: number | null | undefined,
  limit: number | null | undefined,
): { label: string; share: number | null } {
  if (used === null || used === undefined || !limit)
    return { label: "UNKNOWN", share: null };
  return {
    label: `${used.toLocaleString("en-US")} / ${limit.toLocaleString("en-US")}`,
    share: Math.min(1, used / limit),
  };
}

export function shortKey(value: string | null | undefined): string {
  if (!value) return "UNKNOWN";
  return value.length > 12 ? `${value.slice(0, 4)}…${value.slice(-4)}` : value;
}

export function dimensionMap(
  score: LaunchScore | null,
): Record<Dimension, DimensionScore | null> {
  const map = Object.fromEntries(DIMENSIONS.map((d) => [d, null])) as Record<
    Dimension,
    DimensionScore | null
  >;
  for (const item of score?.dimensions ?? []) map[item.dimension] = item;
  return map;
}

// The radar draws only what is known: an UNKNOWN dimension has no point and its
// axis is marked, so a missing value is never drawn as zero.
export function radarGeometry(
  score: LaunchScore | null,
  radius: number,
): {
  axes: { dimension: Dimension; x: number; y: number; known: boolean }[];
  points: { dimension: Dimension; x: number; y: number }[];
} {
  const map = dimensionMap(score);
  const axes = DIMENSIONS.map((dimension, index) => {
    const angle = -Math.PI / 2 + (index * 2 * Math.PI) / DIMENSIONS.length;
    return {
      dimension,
      x: Math.cos(angle) * radius,
      y: Math.sin(angle) * radius,
      known: map[dimension]?.points !== null && map[dimension] !== null,
    };
  });
  const points = axes
    .filter((axis) => axis.known)
    .map((axis) => {
      const share = (map[axis.dimension]?.points ?? 0) / 100;
      return {
        dimension: axis.dimension,
        x: axis.x * share,
        y: axis.y * share,
      };
    });
  return { axes, points };
}

// --- observed curve trades (wallet schema v4, RH-WALLET-DATA-FOUNDATION-01) --------

export type TradeVerdict = "OBSERVED_ONLY" | "INSUFFICIENT_DATA";
export type TradeHistory = "COMPLETE_IN_OBSERVATION" | "INCOMPLETE";

export interface TradeJournal {
  label: string;
  source_key: string;
  status: string;
  lines_done: number;
  counts: Record<string, number>;
  updated_at: string | null;
}

export interface ActiveTradeWallet {
  address: string;
  trades: number;
  mints: number;
  positions_closed: number;
  history: TradeHistory;
  verdict: TradeVerdict;
  bot_like: boolean;
  in_memory: boolean;
}

export interface WalletTradeSummary {
  available: boolean;
  reason?: string;
  scope?: string;
  label?: string;
  trades?: number;
  truncated?: boolean;
  buys?: number;
  sells?: number;
  first_trade_at?: string | null;
  last_trade_at?: string | null;
  wallets?: number;
  mints?: number;
  wallets_in_memory?: number;
  wallets_evaluable?: number;
  wallets_sufficient?: number;
  wallets_history_complete?: number;
  wallets_with_sells_without_buy?: number;
  wallets_with_open_positions?: number;
  wallets_bot_like?: number;
  sufficient_rule?: string;
  import?: {
    journals: TradeJournal[];
    complete: number;
    failed_tx_excluded: number;
    duplicates_skipped: number;
    rejects: Record<string, number>;
    provider_calls: number;
  };
  most_active?: ActiveTradeWallet[];
  most_active_rule?: string;
  // Two address stores, never added up (wallet register vs. trade recordings).
  addresses?: {
    registered: number;
    traders: number;
    overlap: number;
    unique: number;
  };
}

export interface WalletTradePerformance {
  verdict: TradeVerdict;
  verdict_rule: string;
  history: TradeHistory;
  gaps: string[];
  fees_not_observed: string[];
  bot_like: boolean;
  trades: number;
  buys: number;
  sells: number;
  mints: number;
  realized_observed_lamports: number | null;
  cost_basis_matched_lamports: number;
  known_fees_lamports: number;
  positions_closed: number;
  positions_open: number;
  open_cost_basis_lamports: number;
  wins: number;
  losses: number;
  hit_rate: string | null;
  hold_seconds_median: number | null;
  hold_seconds_max: number | null;
  sells_without_buy: number;
  unmatched_tokens: number;
  proceeds_unknown_basis_lamports: number;
  matched_sell_share: string | null;
  non_sol_trades: number;
  // From the trade history enrichment (wallet schema v5); absent before it.
  network_costs_known_lamports?: number;
  tx_cost_coverage?: {
    trades_with_known_cost: number;
    trades_valued: number;
    share: string | null;
  };
  transfers_in?: number;
  transfers_out?: number;
  sells_from_transfer?: number;
  unsupported_movements?: number;
  token_account_history?: { complete: number; mints: number };
}

export interface WalletTradeRow {
  signature: string;
  event_index: number;
  slot: number;
  event_time: string | null;
  mint: string;
  side: "BUY" | "SELL";
  quote: string;
  quote_amount: string;
  token_amount: string;
  known_fees: string;
  curve_kind: string;
  source: string;
}

export interface WalletTrades {
  available: boolean;
  reason?: string;
  address?: string;
  in_memory?: boolean;
  truncated?: boolean;
  performance?: WalletTradePerformance;
  trades?: WalletTradeRow[];
  trades_total?: number;
  observed_from?: string | null;
  observed_to?: string | null;
  last_fetch_at?: string | null;
}

// --- the continuous trade history enrichment (wallet schema v5) ------------------

export type EnrichmentState =
  | "STARTING"
  | "RUNNING"
  | "WAITING_FOR_WORK"
  | "WAITING_FOR_BUDGET"
  | "COOLDOWN"
  | "RECOVERING"
  | "STOPPED"
  | "ERROR"
  | "NOT_REPORTING";

export interface EnrichmentWallet {
  address: string;
  priority: number;
  reasons: string[];
  comparison_sample: boolean;
  state: string;
  items: Record<string, number>;
}

export interface WalletEnrichment {
  available: boolean;
  reason?: string;
  scope?: string;
  controller?: {
    series_id: string;
    state: EnrichmentState;
    reported_state: string;
    reason: string | null;
    window_id: string | null;
    current_wallet: string | null;
    current_mint: string | null;
    started_at: string | null;
    progress_at: string | null;
    heartbeat_at: string | null;
    resume_at: string | null;
    budget?: {
      available?: number;
      binding?: string;
      caps?: Record<string, number>;
      series_used?: number;
      series_used_today?: number;
      windows_today?: number;
    } | null;
    is_fixture: boolean;
  } | null;
  batch?: {
    batch_id: string;
    batch_ids?: string[];
    wallets: EnrichmentWallet[];
    items: Record<string, number>;
    items_total: number;
  } | null;
  batches?: {
    batch_id: string;
    wallets: number;
    items: Record<string, number>;
    items_total: number;
  }[];
  wallets_selected?: number;
  wallets_done?: number;
  wallets_remaining?: number;
  quality?: {
    transactions: Record<string, number>;
    trades_added: number;
    transactions_known_skipped: number;
    token_accounts_confirmed: number;
    token_accounts_not_confirmed: number;
    items_failed: number;
    items_skipped: number;
    unsupported: number;
    items_fully_covered?: number;
    items_done?: number;
    items_total?: number;
  };
  credits?: {
    requests: number;
    reserved: number;
    expected: number;
    requests_today: number;
    reserved_today: number;
    not_ok: number;
    basis: string;
  };
  last_pass?: {
    approval_id: string;
    status: string;
    stop_reason: string | null;
    started_at: string | null;
    finished_at: string | null;
  } | null;
  last_progress_at?: string | null;
}

export type TraderSort =
  | "trades"
  | "activity"
  | "pnl"
  | "hit_rate"
  | "coverage"
  | "mints"
  | "closed"
  | "discovered";
export type TraderStatus =
  | "ALL"
  | "NEW"
  | "RECURRING"
  | "IN_ANALYSIS"
  | "PENDING"
  | "SUFFICIENT"
  | "INCOMPLETE"
  | "BOT_LIKE"
  | "ACTIVE"
  | "ANALYSED"
  | "REFRESH_DUE";
export type TraderQuality =
  | "ALL"
  | "SUFFICIENT"
  | "EVALUABLE"
  | "INSUFFICIENT"
  | "HISTORY_COMPLETE"
  | "SELLS_WITHOUT_BUY"
  | "OPEN_POSITIONS"
  | "ENRICHED";
export type TraderRole =
  "ALL" | "REGISTERED" | "NOT_REGISTERED" | "BOT_LIKE" | "SELECTED";

export interface TraderRow {
  address: string;
  trades: number;
  buys: number;
  sells: number;
  mints: number;
  positions_closed: number;
  positions_open: number;
  realized_observed_lamports: number | null;
  known_fees_lamports: number;
  network_costs_known_lamports?: number;
  trades_with_known_network_cost: number;
  trades_without_known_network_cost: number;
  wins: number;
  closed_sample: number;
  hit_rate: string | null;
  hold_seconds_median: number | null;
  sells_without_buy: number;
  matched_sell_share: string | null;
  history: TradeHistory;
  verdict: TradeVerdict;
  evaluable: boolean;
  bot_like: boolean;
  gaps: string[];
  first_trade_at: string | null;
  last_trade_at: string | null;
  last_fetch_at: string | null;
  registered: boolean;
  roles: string[];
  enrichment: string | null;
  // The continuous operation's view (wallet schema 7; null before).
  first_known_at?: string | null;
  first_imported_at?: string | null;
  first_source_key?: string | null;
  active_days?: number | null;
  analysis_state?: string | null;
  next_need?: string | null;
  intake_priority?: number | null;
  bot_flags?: string[];
}

export interface TraderPage {
  available: boolean;
  reason?: string;
  total?: number;
  offset?: number;
  limit?: number;
  rule?: string;
  rows?: TraderRow[];
}

export interface TraderQuery {
  q: string;
  sort: TraderSort;
  descending: boolean;
  quality: TraderQuality;
  role: TraderRole;
  status?: TraderStatus;
  offset: number;
  limit: number;
}

/** The trader table's read path; invalid search text is left out, never sent. */
export function tradersPath(query: TraderQuery): string {
  const params = new URLSearchParams({
    trader_sort: query.sort,
    order: query.descending ? "desc" : "asc",
    trader_quality: query.quality,
    trader_role: query.role,
    trader_status: query.status ?? "ALL",
    offset: String(Math.max(0, Math.floor(query.offset))),
    limit: String(Math.min(100, Math.max(1, Math.floor(query.limit)))),
  });
  const q = query.q.trim();
  if (/^[1-9A-HJ-NP-Za-km-z]{1,44}$/.test(q)) params.set("q", q);
  return `wallets/trades/wallets?${params}`;
}

export interface EnrichmentRulesFigures {
  passes: number;
  requests: number;
  reserved: number;
  not_ok: number;
  trades_added: number;
  items_done: number;
  items_fully_covered: number;
  cache_hits: number;
  discoveries_found: number;
  wallets_touched: number;
  billed_estimate: number;
  reserved_per_added_trade: number | null;
  requests_per_added_trade: number | null;
  reserved_per_closed_gap: number | null;
  requests_per_wallet: number | null;
  not_ok_share: number | null;
}

export interface EnrichmentMeasurement {
  available: boolean;
  reason?: string;
  kind?: "LIVE";
  by_pass_rules?: Record<string, EnrichmentRulesFigures>;
  comparison?: {
    wallets_compared: number;
    wallets_with_improved_cost_basis: number;
    sells_without_buy_resolved: number;
    sufficient_before: number;
    sufficient_after: number;
    evaluable_before: number;
    evaluable_after: number;
    basis: string;
  };
  unreadable?: Record<string, number>;
  accounts?: {
    available: boolean;
    by_source_and_state?: Record<string, number>;
    confirmed?: number;
    discoveries?: Record<string, number>;
    discoveries_from_cache?: number;
  };
}

export function walletTradesPath(address: string): string {
  return `wallets/${encodeURIComponent(address)}/trades?limit=25`;
}

/** Lamports (number or integer string) as SOL text; never a guess for null. */
export function lamportsAsSol(
  value: number | string | null | undefined,
): string {
  if (value === null || value === undefined || value === "") return "unbekannt";
  let lamports: bigint;
  try {
    lamports = BigInt(value);
  } catch {
    return "unbekannt";
  }
  const zero = BigInt(0);
  const unit = BigInt(1_000_000_000);
  const negative = lamports < zero;
  const abs = negative ? -lamports : lamports;
  const whole = abs / unit;
  const frac = (abs % unit).toString().padStart(9, "0").slice(0, 4);
  return `${negative ? "−" : ""}${whole.toString()},${frac} SOL`;
}

// --- the continuous wallet operation (wallet schema 7) ---------------------------

export interface OperationDiscovery {
  state: string;
  reason: string | null;
  launch_feed: string;
  watching: string[];
  last_trade_at: string | null;
  last_new_trader_at: string | null;
  last_launch_at: string | null;
  session_bytes: number;
  sessions: number;
  reconnects: number;
  trades_new: number;
  traders_new: number;
  late_notifications?: number;
  errors: Record<string, number>;
  reporting?: boolean;
}

export interface OperationController {
  series_id: string | null;
  state: string | null;
  stored_state?: string;
  reason: string | null;
  reporting: boolean;
  heartbeat_at: string | null;
  progress_at?: string | null;
  window_id?: string | null;
  current_wallet?: string | null;
  current_mint?: string | null;
  resume_at?: string | null;
  mode?: "PERMANENT" | "SERIES" | string;
  recoveries?: number;
  database_fault?: string | null;
  last_intake_at?: string | null;
  // Wallet schema 9 (RH-WALLET-INTELLIGENCE-OPTIMIZATION-02).
  last_fault?: { reason: string; at: string } | null;
  pass_revision?: string | null;
  supervisor?: OperationSupervisor | null;
  billing?: OperationBilling | null;
  intake_plan?: {
    mode: string;
    day_wallets: number;
    backlog_target: number;
    open_items: number;
  } | null;
}

export interface OperationSupervisor {
  kind: "LAUNCHD" | "MANUAL" | string;
  label?: string;
  started_at?: string;
  restarts?: number;
  last_exit?: number | null;
  last_exit_at?: string;
  hold?: string | null;
}

export interface OperationBilling {
  policy: string;
  policy_reason: string | null;
  policy_id: string;
  running: string | null;
  running_ends_at: string | null;
  days_left: number | null;
  next_registered: string | null;
  verification: string;
  last?: { policy: string; registered: string | null; reason: string | null };
  error?: string;
}

export interface OperationGrowth {
  unique_addresses: number;
  registered: number;
  traders: number;
  new_traders_today: number;
  new_traders_7d: number;
  new_traders_30d: number;
  imported_today: number;
  recurring_traders: number;
  bot_like: number;
  trades_today: number;
  trades_live: number;
  creators: number;
  in_queue: number;
  pending_intake: number;
  analysed: number;
  auto_admitted: number;
  improved_history: number;
  last_trade_received_at: string | null;
  last_trade_imported_at: string | null;
  last_live_trade_at: string | null;
}

export interface OperationDay {
  day: string;
  new_traders: number;
  cumulative_traders: number;
  new_trades: number;
  history_trades_added: number;
  live_new_traders: number;
  discovery_credits_reserved: number;
  discovery_credits_estimated: string;
  reserved_per_new_trader: number | null;
}

export interface OperationBudget {
  day: string;
  reserved_today: number;
  estimated_today: string;
  billed_today: number | null;
  connected_seconds_today: number;
  outage_seconds_today: number;
  reconnects_today: number;
  trades_today: number;
  traders_new_today: number;
  launches_today: number;
  tasks_created_today: number;
  errors_today: Record<string, number>;
}

export interface WalletOperation {
  available: boolean;
  reason?: string;
  schema?: number;
  controller?: OperationController;
  discovery?: OperationDiscovery | null;
  next_step?: { code: string; at: string | null; reason?: string | null };
  growth?: OperationGrowth;
  history?: OperationDay[];
  discovery_budget?: OperationBudget;
  operation?: PermanentOperation | null;
  markets?: Record<string, number>;
}

// Wallet schema 8 (RH-PERMANENT-WALLET-INTELLIGENCE-01): lifecycle,
// populations, queue, analysis, growth origin, budget, efficiency, quality.
export interface PermanentOperation {
  lifecycle: Record<string, number>;
  populations: {
    register: number;
    traders: number;
    wallets: number;
    not_wallets: number;
    by_kind: Record<string, number>;
    roles: Record<string, number>;
  };
  new_traders_24h: number;
  origin: {
    total: Record<string, number>;
    by_day: Array<{ day: string } & Record<string, number | string>>;
  };
  queue: {
    items: Record<string, number>;
    open_items: number;
    open_wallets: number;
    in_analysis: string[];
  };
  analysis: {
    last_success_at: string | null;
    windows_today: number;
    trades_added_today: number;
  };
  budget: {
    enrichment_reserved_today: number;
    enrichment_requests_today: number;
    billed_today: number | null;
  };
  efficiency: {
    days: number;
    reserved_per_new_wallet: number | null;
    reserved_per_added_trade: number | null;
    reserved_per_newly_sufficient_wallet: number | null;
    avoided_requests: number;
    cache_hit_rate: number | null;
    enrichment_reserved: number;
    enrichment_requests: number;
    discovery_reserved: number;
    basis: string;
  };
  quality: {
    sufficient: number;
    partial: number;
    missing_cost_basis: number;
    items_failed_or_skipped: number;
    transactions: Record<string, number>;
    unsupported_7d: number;
    became_sufficient_by_day: Array<{ day: string; wallets: number }>;
    selection_bias: string;
  };
  pumpswap_program: string;
  // Wallet schema 9: analysis windows from the ledger, pace, PumpSwap coverage.
  windows?: OperationWindows;
  speed?: OperationSpeed;
  pumpswap?: {
    program: string;
    decoder: string;
    trades: number;
    unsupported: number;
    coverage: number | null;
  };
}

export interface OperationMethodUse {
  requests: number;
  reserved: number;
  expected: number;
  failed: number;
  billed: number | null;
}

export interface OperationWindow {
  window_id: string;
  state: string;
  issued_at: string | null;
  finished_at: string | null;
  credit_limit: number;
  request_limit: number;
  requests: number;
  reserved: number;
  failed_requests: number;
  credit_use: number | null;
  request_use: number | null;
  stop_reason: string | null;
  pass_revision: string | null;
}

export interface OperationWindows {
  days: number;
  count: number;
  running: number;
  completed: number;
  requests_today: number;
  reserved_today: number;
  failed_today: number;
  by_method: Record<string, OperationMethodUse>;
  avoided: Record<string, number>;
  recent: OperationWindow[];
  basis: string;
}

export interface OperationSpeed {
  days: number;
  finished: number;
  items_per_day: number;
  open_items: number;
  oldest_pending_at: string | null;
  days_to_clear: number | null;
  analysed_by_day: Array<{ day: string; items: number }>;
  items_finished_7d: number;
  wallets_admitted_7d: number;
  wallets_completed_7d: number;
  queue_net_growth_7d: number;
  keeping_pace: "KEEPING_PACE" | "FALLING_BEHIND" | "UNKNOWN" | string;
  new_wallets: { today: number; h24: number; d7: number; d30: number };
}

// --- wallet intelligence analytics (wallet schema v10) ----------------------------
// Persisted by the local analytics run; the cockpit only reads. Observed figures
// (recorded trades) and hypothetical ones (the delayed follower) stay apart.

export type IntelView =
  | "all"
  | "qualified"
  | "economic"
  | "consistent"
  | "reproducible"
  | "post_check"
  | "early"
  | "active"
  | "new"
  | "risk"
  | "groups"
  | "needs_analysis";

export type IntelSort =
  | "ci_low"
  | "net_closed"
  | "net_realized"
  | "roi"
  | "hit_rate"
  | "profit_factor"
  | "max_drawdown"
  | "closed"
  | "mints"
  | "hold"
  | "entry_age"
  | "without_top1"
  | "repro_30"
  | "last_trade"
  | "trades";

export type IntelDimension =
  | "PERFORMANCE"
  | "CONSISTENCY"
  | "RISK"
  | "REPRODUCIBILITY"
  | "DATA_QUALITY"
  | "NETWORK_RISK"
  | "ACTIVITY";

export type IntelRow = {
  rank: number | null;
  address: string;
  watch_state: string | null;
  watch_reason: string | null;
  profiles: string[];
  positions_closed: number | null;
  positions_open: number | null;
  closed_mints: number | null;
  mints: number | null;
  trades: number | null;
  observed_days: number | null;
  net_closed_sol: string | null;
  net_realized_sol: string | null;
  roi: number | null;
  hit_rate: number | null;
  profit_factor: number | null;
  max_drawdown_sol: string | null;
  hold_median_seconds: number | null;
  entry_age_median_seconds: number | null;
  net_without_top1_sol: string | null;
  ci_low_sol: string | null;
  ci_high_sol: string | null;
  p_value: number | null;
  significant: boolean | null;
  repro_sol: Record<string, string | null>;
  levels: Record<IntelDimension, string | null>;
  relation_kinds: string[];
  qualified: boolean | null;
  last_trade_at: string | null;
  first_known_at: string | null;
  computed_at: string | null;
  stale: boolean | null;
  error: string | null;
};

type Unavailable = { available: false; reason: string };

export interface IntelRunView {
  run_id: string;
  started_at: string;
  finished_at: string | null;
  state: string;
  trigger: string;
  changed: number;
  computed: number;
  failed: number;
  remaining_stale: number;
  seconds: number | null;
}

export type IntelOverview =
  | Unavailable
  | {
      available: true;
      generated_at: string;
      rules: string;
      figures: Record<string, number>;
      definitions: {
        key: string;
        label: string;
        rule: string;
        source: string;
        count: number | null;
      }[];
      watch_states: Record<string, number>;
      levels: Record<string, Record<string, number>>;
      minimums: Record<string, number>;
      fdr_q: number;
      views: Record<string, string>;
      last_run: {
        run_id: string;
        started_at: string | null;
        finished_at: string | null;
        state: string;
        trigger: string;
        computed: number;
        failed: number;
        remaining_stale: number;
        seconds: number | null;
      } | null;
      operation: {
        enabled: boolean;
        activated_at: string | null;
        activated_by: string | null;
        last_check: IntelRunView | null;
        last_success: IntelRunView | null;
        last_computation: IntelRunView | null;
        pending: number;
        errors: number;
        next_at: string | null;
        newest_import_at: string | null;
      };
      stale: boolean;
      stale_rule: string;
      series: {
        days: ({ day: string } & Record<string, unknown>)[];
        new_traders_by_day: Record<string, number>;
        trades_by_day: Record<string, number>;
      };
      scatter: {
        address: string;
        closed: number;
        net_closed_sol: string | null;
        roi: number | null;
        max_drawdown_sol: string | null;
        hold_median_seconds: number | null;
        entry_age_median_seconds: number | null;
        watch_state: string | null;
        quality_level: string | null;
      }[];
      aggregates: {
        delay_curve_size_sol: string;
        delays: Record<
          string,
          {
            wallets: number;
            wallets_evaluated: number;
            closed_curve_positions: number;
            priced_positions: number;
            follower_net_lamports: number;
            wallet_net_same_positions_lamports: number;
            follower_positive_positions_share: number | null;
          }
        >;
        profiles: Record<string, number>;
        kind: string;
      } | null;
      relations: Record<string, unknown> | null;
      cost_model: IntelCostModel | null;
      cost_model_at: string | null;
      discovery: {
        markets_by_state: Record<string, number>;
        newest_market_at: string | null;
      };
      label: string;
    };

export type IntelCostModel = {
  version: string;
  generated_at: string | null;
  in_force: {
    version: string;
    reserved: Record<string, number>;
    basis: string;
  };
  proposal: {
    version: string;
    reserved: Record<string, number>;
    basis: string;
    notes: string[];
  };
  evidence: Record<
    string,
    {
      documented: number | string;
      worst_case: number | string;
      kind: string;
      status: string;
      sources: string[];
    }
  >;
  calibration: {
    answered_by_method: Record<string, number>;
    predicted_if_billed_1: number;
    predicted_if_worst_case: number;
    verdict: string;
    plan: string[];
    since: string | null;
    until: string | null;
  } | null;
  projections:
    | {
        model: string;
        day_credits_reserved: number;
        reserved_per_item: number;
        items_per_day: number;
        wallets_per_day: number | null;
        reserved_per_wallet: number | null;
        reserved_per_evaluable_wallet: number | null;
        days_to_clear_queue: number | null;
        worst_case_guard_applied: boolean;
        needs_approval: boolean;
      }[]
    | null;
  measured_throughput: Record<string, number | null> | null;
  decision: string;
};

export type IntelRanking =
  | Unavailable
  | {
      available: true;
      view: IntelView;
      view_rule: string | null;
      sort: IntelSort;
      order: "asc" | "desc";
      total: number;
      offset: number;
      limit: number;
      rows: IntelRow[];
      ordering_rule: string;
      empty_reason: string | null;
    };

export type IntelDimensionDetail = {
  level: string;
  value: unknown;
  basis: string;
  inputs: Record<string, unknown>;
  coverage: unknown;
  uncertainty: unknown;
  missing: string[];
};

export type IntelWallet =
  | Unavailable
  | {
      available: true;
      summary: IntelRow;
      detail: {
        metrics?: Record<string, unknown>;
        behaviour?: Record<string, unknown>;
        replication?: Record<string, unknown>;
        quality?: Record<string, unknown>;
        dimensions?: Record<string, IntelDimensionDetail>;
        qualification?: Record<string, unknown>;
        hints?: unknown[];
      } & Record<string, unknown>;
      missing_information: string[];
      history: {
        at: string | null;
        from: string | null;
        to: string;
        reason: string | null;
        changes: unknown;
        figures: unknown;
      }[];
      relations: {
        hint_key: string;
        kind: string;
        category: string;
        members: string[];
        strength: number | null;
        evidence: unknown;
        counter: string | null;
        current: boolean;
        first_seen_at: string | null;
      }[];
      snapshots: {
        snapshot_id: string;
        group: string;
        rank: number | null;
        taken_at: string | null;
        exploratory: boolean;
      }[];
      label: string;
    };

export type IntelCompare =
  Unavailable | { available: true; rows: IntelRow[]; missing: string[] };

export type IntelRelations =
  | Unavailable
  | {
      available: true;
      nodes: {
        address: string;
        watch_state: string | null;
        net_closed_sol: string | null;
      }[];
      edges: {
        source: string;
        target: string;
        kind: string;
        category: string;
      }[];
      hints: {
        hint_key: string;
        kind: string;
        category: string;
        members: string[];
        strength: number | null;
        evidence: unknown;
        counter: string | null;
      }[];
      label: string;
    };

export type IntelValidation =
  | Unavailable
  | {
      available: true;
      generated_at: string;
      snapshots: {
        snapshot_id: string;
        taken_at: string;
        data_cutoff: string | null;
        exploratory: boolean;
        counts: Record<string, unknown> | null;
        coverage: Record<string, unknown> | null;
        params_digest: string;
        rules_version: string;
        horizons: {
          horizon_hours: number;
          due_at: string;
          status: string;
          by_group: Record<string, unknown> | null;
          comparison: Record<string, unknown> | null;
          evaluated_at: string | null;
        }[];
      }[];
      validated: string[];
      validated_rule: string;
      rules: {
        horizons_hours: number[];
        market_sources: string[];
        independence: string;
        exploratory_note: string;
      };
    };

export const INTEL_PAGE = 25;

export function intelRankingPath(query: {
  view: IntelView;
  q?: string;
  state?: string;
  profile?: string;
  minClosed?: number;
  sort: IntelSort;
  order: "asc" | "desc";
  offset: number;
  limit?: number;
}): string {
  const params = new URLSearchParams({
    view: query.view,
    rank_sort: query.sort,
    order: query.order,
    offset: String(query.offset),
    limit: String(query.limit ?? INTEL_PAGE),
  });
  if (query.q) params.set("q", query.q);
  if (query.state && query.state !== "ALL") params.set("state", query.state);
  if (query.profile && query.profile !== "ALL")
    params.set("profile", query.profile);
  if (query.minClosed) params.set("min_closed", String(query.minClosed));
  return `wallets/intelligence/ranking?${params.toString()}`;
}

export function intelComparePath(addresses: string[]): string {
  return `wallets/intelligence/compare?addresses=${addresses.slice(0, 5).join(",")}`;
}
