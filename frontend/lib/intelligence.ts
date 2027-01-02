// The hub over all Solana Intelligence modules: what its read-only routes answer,
// and the words the pages use for it. Nothing here computes a result.
import type { MarketRow } from "@/lib/market";
import { signalsHref, type Item, type StrategyId } from "@/lib/signals";

export interface Away {
  available: false;
  reason: string;
}
export type Part<T> = (T & { available: true }) | Away;

const AWAY: Record<string, string> = {
  NOT_CONFIGURED: "Diese Quelle ist nicht eingerichtet.",
  SIGNAL_STORE_NOT_CONFIGURED: "Der Signalspeicher ist nicht eingerichtet.",
  WALLET_DATABASE_NOT_CONFIGURED:
    "Die Wallet-Datenbank ist nicht eingerichtet.",
  SIGNAL_SCHEMA_MISSING: "Der Signalspeicher hat noch keine Tabellen.",
  SIGNAL_SCHEMA_OTHER_VERSION:
    "Der Signalspeicher hat einen anderen Schemastand als diese Anzeige.",
  MARKET_SCHEMA_MISSING: "Der Marktbestand hat noch keine Tabellen.",
  MARKET_SCHEMA_OTHER_VERSION:
    "Der Marktbestand hat einen anderen Schemastand als diese Anzeige.",
  TOO_SLOW: "Die Quelle hat nicht rechtzeitig geantwortet.",
  UNREACHABLE: "Die Quelle ist gerade nicht erreichbar.",
  NO_SCHEMA: "Die Quelle hat noch keine Tabellen.",
  NO_BACKUP: "Es wurde noch keine Sicherung erstellt.",
  UNREADABLE: "Der Stand ist nicht lesbar.",
  NO_RECORDING: "In diesem Zeitraum wurde keine Beobachtung aufgezeichnet.",
  NO_SIMULATION_REPORT: "Es liegt kein Simulationsbericht vor.",
  SIMULATION_NOT_COMPUTABLE:
    "Die Aufzeichnung reicht für eine Simulation nicht aus.",
  SIMULATION_REPORT_UNREADABLE: "Der Simulationsbericht ist nicht lesbar.",
  REPORT_WITHOUT_RECORDING:
    "In den 24 Stunden vor dem Bericht wurde nichts beobachtet.",
};
export const awayText = (reason: string): string =>
  AWAY[reason] ?? "Die Quelle ist gerade nicht lesbar.";

export type HubView =
  "hub" | "markets" | "wallets" | "strategies" | "signals" | "operations";
export const HREF: Record<HubView, string> = {
  hub: "/solana/intelligence",
  markets: "/solana/market-intelligence",
  wallets: "/solana/wallets",
  strategies: "/solana/strategy-research",
  signals: "/solana/signal-intelligence",
  operations: "/solana/operations",
};
export const viewHref = (view: string): string =>
  HREF[view as HubView] ?? HREF.operations;

export interface Alert {
  code: string;
  level: "error" | "warn" | "info";
  text: string;
  view: string;
}

export interface Book {
  candidates: number;
  entered: number;
  closed: number;
  pending: number;
  unresolved: number;
  unresolved_share: number | null;
  net: number | null;
  mean: number | null;
  median: number | null;
  hit_rate: number | null;
  tokens: number;
  days: number;
  low: number | null;
  high: number | null;
  without_top1: number | null;
  best_token_share: number | null;
  conservative: number | null; // every open exit taken as a total loss
  top_group_share: number | null;
}

export interface Criterion {
  key: string;
  name: string;
  have: number | null;
  need: number;
  met: boolean;
}

export interface StrategyRow {
  key: StrategyId;
  name: string;
  rule: string;
  reasons: { key: string | null; text: string; signals: number }[];
  counts: {
    total: number;
    live: number;
    reconstructed: number;
    forward: number;
    qualified: number;
    qualified_forward: number;
    open: number;
    rejected: number;
    expired: number;
  };
  stage: string | null;
  stage_name: string | null;
  frozen_at: string | null;
  source: string | null;
  verdicts: Record<string, string>;
  checks: string[]; // the mandatory checks that apply to this strategy
  confirmed: boolean; // a stored verdict says so; the minimums alone do not
  forward_positions: number;
  books: { secure: Book | null; research: Book | null };
  // Only `forward` counts for a verdict; `explored` is the whole stored sample.
  progress: { forward: Criterion[]; explored: Criterion[] };
}

export interface HubSignals {
  from: string | null;
  until: string | null;
  rules_version: string;
  signals: number;
  markets: number;
  qualified: number;
  qualified_forward: number;
  simulated: number;
  unresolved: number;
  best_refused: Item | null;
  wallets: number;
  wallets_across: number;
  groups: number;
  conspicuous_group: number;
  fixtures: number;
  states: Record<string, number>;
  state_names: Record<string, string>;
  paper: { signal: number; open: number; closed: number; unresolved: number };
  rejected: number;
  expired: number;
  invalidated: number;
  service: { state: string; name: string; heartbeat_at: string | null };
  last_run: { finished_at: string | null } | null;
}

export interface HubMarkets {
  at: string | null;
  registered: number;
  evaluated: number;
  persistent: number | null;
  persistent_open: number | null;
  liquidity_known: number | null;
  liquidity_250k: number | null;
  traded_24h: number | null;
  observed_share_24h: number | null;
  observed_seconds_24h: number | null;
  capture: {
    state: string;
    text: string;
    heartbeat_at: string | null;
    last_trade_at: string | null;
    last_launch_at: string | null;
    watching: string[];
    slots: number | null;
  };
  service: { state: string; text: string; stale: boolean };
}

export interface HubWallets {
  traders: number;
  across: number;
  new_24h: number;
  sufficient: number;
  relations: number;
}

export interface Look {
  group: string;
  strategies: string[]; // strategies, or the exits as a whole
  hours: number;
  frozen_at: string | null;
  window_until: string | null;
  earliest_at: string | null;
  state: string;
  waiting_for: string | null;
  missing_markets: number;
  evaluated_at: string | null;
  verdicts: Record<string, string>;
}

export interface Forward {
  looks: Look[];
  next: Look | null;
  missing: Record<string, string>;
  settling: {
    signals_seconds: number;
    research_seconds: number;
    patience_seconds: number;
  };
}

export interface Hub {
  now: string;
  mode: string;
  trade_release: string;
  register: Record<string, string>;
  alerts: Alert[];
  signals: Part<HubSignals>;
  markets: Part<HubMarkets>;
  wallets: Part<HubWallets>;
  strategies: Part<{
    items: StrategyRow[];
    case: Record<string, unknown>;
    minimums: Record<string, number>;
  }>;
  forward: Forward;
}

// --- the inflow -------------------------------------------------------------------------

export type BucketState = "OBSERVED" | "QUIET" | "PAUSED" | "NO_RECORDING";
export interface Bucket {
  at: string;
  state: BucketState;
  trades: number | null;
  wallets: number | null;
  launches: number;
  covered: number;
  seconds: number;
}
export interface Gap {
  from: string;
  until: string;
  open: boolean;
  seconds: number;
  cause: string;
}
export interface Inflow {
  hours: number;
  bucket_seconds: number;
  from: string;
  until: string;
  buckets: Bucket[];
  total: number;
  history_imported: number;
  mean: number | null;
  peak: { at: string; trades: number } | null;
  wallets_new: number;
  launches: number;
  last_trade_at: string | null;
  watching_now: boolean;
  observed_seconds: number;
  observed_share: number | null;
  gaps: Gap[];
}
export const BUCKET: Record<BucketState, string> = {
  OBSERVED: "beobachtet",
  QUIET: "beobachtet, kein Trade (Marktstille)",
  PAUSED: "nicht beobachtet",
  NO_RECORDING: "keine Aufzeichnung",
};
export const CAUSE: Record<string, string> = {
  HOURLY_BUDGET: "Budgetpause bis zur nächsten Stundenfreigabe",
  NOT_WATCHED: "kein Markt in Beobachtung",
  NO_RECORDING: "Aufzeichnung ausgefallen",
};

// --- activities and the agents ------------------------------------------------------------

export interface Activity {
  id: string;
  kind: "market" | "wallet" | "signal";
  at: string;
  text: string;
  mint?: string | null;
  wallet?: string | null;
  signal?: string | null;
  symbol?: string | null;
  type: string;
}
export interface Activities {
  items: Activity[];
  next: { before: string; skip: number } | null;
  missing: Record<string, string>;
}
export const activityHref = (item: Activity): string | null =>
  item.signal
    ? `${HREF.signals}?signal=${item.signal}`
    : item.wallet
      ? `${HREF.wallets}?wallet=${item.wallet}`
      : item.mint
        ? `${HREF.markets}?token=${item.mint}`
        : null;

export interface AgentEntry {
  at: string;
  task: string;
  agent: string;
  reason: string;
  status: string;
  missing: string[];
  verdict: string;
  evidence: string[];
  influence: string;
}
export type Protocol = Part<{
  register: Record<string, string>;
  verdicts: Record<string, string>;
  items: { signal: Item; recorded_at: string; agents: AgentEntry[] }[];
}>;
export const INFLUENCE: Record<string, string> = {
  BLOCKS: "verhindert ein Signal",
  ALLOWS: "steht nicht entgegen",
  NONE: "ohne Einfluss",
};

// --- quality and latency --------------------------------------------------------------------

export interface Metric {
  key: string;
  name: string;
  numerator: number | null;
  denominator: number | null;
  share: number | null;
  unit: string;
  basis: string;
  limits: string;
  state: "KNOWN" | "UNKNOWN";
  reason: string | null;
}
export interface Quality {
  hours: number;
  from: string;
  until: string;
  capture: Part<{
    metrics: Metric[];
    interruptions: {
      covers: string;
      known: boolean;
      budget_seconds: number;
      budget_pauses: number;
      other_seconds: number;
      missing_seconds: number;
      list: Gap[];
      basis: string;
    };
    stream: {
      connected_seconds: number | null;
      outage_seconds: number | null;
      reconnects: number | null;
      from_day: string;
      until_day: string;
      basis: string;
      ends: Record<string, number>;
    };
  }>;
  signals: Part<{
    signals: number;
    modes: Record<string, number>;
    recorded_much_later: number;
    truncated: boolean;
    failures: {
      signals: number;
      groups: Record<string, number>;
      checks: {
        key: string;
        name: string;
        passed: number;
        refused: number;
        open: number;
      }[];
      improvements: {
        key: string;
        name: string;
        how: string;
        cost: string;
        affected: number;
        alone: number;
        among_undecided: number;
      }[];
      smallest_sets: { needs: string[]; signals: number }[];
    };
    metrics: Metric[];
  }>;
  ages: Part<{
    items: {
      key: string;
      name: string;
      at: string | null;
      age_seconds: number | null;
    }[];
  }>;
}
export const FAILURE: Record<string, string> = {
  PASSED: "Alles bestanden",
  MERITS_ONLY: "Nur fachlich gescheitert",
  MERITS_AND_DATA: "Fachlich gescheitert und Daten fehlen",
  DATA_ONLY: "Nur wegen fehlender Daten offen",
};
export const WATCH_END: Record<string, string> = {
  QUIET: "keine Trades mehr",
  CONNECTION_ENDED: "Verbindung beendet",
  STORM_CAP: "Mengengrenze erreicht",
  FIRST_LOOK_DONE: "erster Blick beendet",
  LOW_YIELD: "zu wenige Trades je Nachricht",
  RUNNING: "läuft noch",
  RUN_ENDED: "Dienst angehalten",
  GRADUATED: "Markt hat die Kurve verlassen",
  WATCH_TIME: "längste Dauer erreicht",
};

export interface Spread {
  n: number;
  median: number | null;
  p95: number | null;
  max: number | null;
}
export interface LatencyRow {
  strategy: StrategyId;
  mode: string;
  signals: number;
  steps: Record<string, Spread>;
}
export interface Latency {
  hours: number;
  live_seconds: number;
  capture: Part<{
    trades: number;
    truncated: boolean;
    receipt: Spread;
    storage: Spread;
    research_every: Spread;
  }>;
  signals: Part<{
    signals: number;
    truncated: boolean;
    modes: Record<string, string>;
    rows: LatencyRow[];
  }>;
  display: { state: string; every_seconds: number; text: string };
}

// --- efficiency: measured observation and signals, simulated rules ------------------------------

export interface Quantiles {
  n: number;
  min: number | null;
  p50: number | null;
  p75: number | null;
  p90: number | null;
  p95: number | null;
  p99: number | null;
  max: number | null;
}
export interface EfficiencyRow {
  strategy: StrategyId;
  live: number;
  reconstructed: number;
  before_operation: number;
  missing_moments: number;
  in_time: number;
  in_time_open: number;
  event_to_receipt: Quantiles;
  receipt_to_stored: Quantiles; // by the latest moment of each
  receipt_to_stored_at_least?: Quantiles; // by the earliest
  event_to_stored: Quantiles;
  by_class: Record<string, number>;
  valid_seconds: number;
}
export interface Range {
  mean: number;
  low: number;
  high: number;
}
export interface Procedure {
  key: string;
  name: string;
  time_share: Range;
  market_hours: Range;
  market_hours_with_trades: Range;
  usable_trades: Range;
  signals: Range;
  timely: Range;
  decided: Range;
  credits: Range;
  credits_per_decided: number | null;
  at_least_300: Range;
  timely_possible: Range;
  timely_possible_per_1000: number | null;
  decided_possible: Range;
  checkable: Range;
  checkable_possible: Range;
  requests: Range;
  checks: "VERIFIED" | "NOT_VERIFIED";
  most_requests: number;
  whole_watch_share: number | null;
  requests_allowed: number;
  approval: "NONE" | "HIGHER_REQUEST_LIMIT";
}
interface Answers {
  yes: number;
  no: number;
  unknown: number;
}
export interface MethodReport {
  at: string;
  groups: {
    group: string;
    name: string;
    side: "RUNNING" | "FAST" | "MIXED";
    signals: number;
    independent: number;
    qualified: number;
    executable: Answers;
    exploratory: Answers;
  }[];
  not_comparable?: number | null; // stored, but in none of the groups
  // Missing from an older report: the gain of its whole time is no stand-in.
  since_service?: {
    from: string;
    before: number;
    rows: {
      strategy: StrategyId;
      signals: number | null;
      in_time_running: number;
      in_time_running_open: number | null;
      in_time_fast: number;
    }[];
  } | null;
  decisions: { state: string; rows: Record<string, number | string>[] };
  lookahead: {
    state: string;
    kinds: Record<string, string>;
    sources: Record<string, string>;
    signals: number;
    strongest: Record<string, number>;
    rows: ({ strategy: StrategyId; source: string; used: number } & Record<
      string,
      number | string
    >)[];
    note: string;
    verdict_changed: number;
    // An older API does not tell these two.
    verdict_not_comparable?: number;
    trigger_gone?: number;
    // Of these, missing at the beginning of the run, too.
    trigger_gone_at_both?: number;
    checks_changed: number;
  };
  obstacles: Record<
    string,
    {
      signals: number;
      without_any: number;
      ways: Record<string, string>;
      note: string;
      rows: {
        obstacle: string;
        name: string;
        way: string;
        affected: number;
        alone: number;
        if_removed?: { fully_checkable: number; without_a_refusal: number };
      }[];
      if_improved: Record<
        string,
        { fully_checkable: number; without_a_refusal: number }
      >;
    }
  >;
  slower: Record<
    string,
    {
      model: Record<string, number>;
      found: number;
      in_time: number;
      still_in_time: number;
      lost: number;
    }
  >;
  holdout: {
    state: string;
    reason: string | null;
    unseen_days: number;
    earliest: string;
    looked_until?: string;
    needs_its_own_recording?: boolean;
    explored?: {
      usable_trades_per_1000: number;
      usable_trades_per_1000_s0: number;
    } | null;
  };
}
export interface WindowSet {
  state: string;
  strategies: Record<
    string,
    { signals: number; lengths: Record<string, Record<string, number>> }
  >;
}
export interface StageRow {
  strategy: StrategyId;
  class: string;
  signals: number;
  within: Record<string, number | null>;
  total: Quantiles;
  steps: Record<string, { p50: number | null; unknown_share: number | null }>;
}
export interface StageSet {
  state: string;
  names: Record<string, string>;
  unknown: Record<string, string | null>;
  before_the_service?: number | null; // received before it ran, and in no row
  rows: StageRow[];
}
export interface EvidenceReport {
  at: string;
  day: {
    state: string;
    from: string;
    until: string;
    pauses: { state: string; seconds?: Record<string, number> };
    limits: {
      names: Record<string, string>;
      rows: Record<string, { pauses: number; seconds: number }>;
    };
    markets: { observed: number; by_class: Record<string, number> };
    parallel: Record<string, number>;
    candidates: {
      rows: Record<
        string,
        { signals: number; markets: number; per_1000: number | null }
      >;
      late_share: number | null;
      reconstructed_share: number | null;
    };
    per_credit: Record<string, number | null>;
    credits: { in_window: number | null };
  };
  windows: {
    states: Record<string, string>;
    markets: Record<string, number>;
    markets_seen: number;
    operated: WindowSet;
    fast: WindowSet;
    fast_with_running_proofs: WindowSet;
  };
  stages: { operated: StageSet; fast: StageSet };
  reach: {
    reasons: Record<string, string>;
    rows: Record<string, Record<string, Record<string, number>>>;
    operated: { all: number; compared: number; left_out: number };
  };
  safety: {
    operated: {
      state: string;
      signals: number;
      readings: number;
      used_by_a_signal: number;
      not_looked_up?: number;
      by_signal: Record<string, number>;
    };
    orders: {
      order: string;
      name: string;
      credits: number;
      signals: number;
      before: number;
      in_time: number;
    }[];
  };
  dollar: { state: string; dollar_markets: number; pairs: number };
}
export interface Efficiency {
  hours: number;
  from: string;
  until: string;
  active: boolean;
  observation: Part<{
    from: string;
    complete: boolean;
    coverage: {
      share: number | null;
      market_hours: number;
      market_hours_with_trades: number;
      markets: number;
      pauses: number;
      longest_pause_seconds: number;
      at_least: Record<string, number>;
    };
    ends: Record<string, { watches: number; hours: number; trades: number }>;
    trades: number;
    usable_trades: number;
    wallets: number;
    new_wallets: number;
    targets: number[];
    trade_share: number | null;
  }>;
  signals: Part<{
    classes: Record<string, string>;
    rows: EfficiencyRow[];
    order: Record<string, number>;
  }>;
  simulation: Part<{
    at: string;
    evaluation: { from: string; until: string };
    optimism: number;
    targets: {
      share: number;
      state: string;
      by: string[]; // on a weak simulated day: at most one in twenty is weaker
      by_the_mean_only?: string[];
    }[];
    limits: string[];
    // Per half of the recording: the model of today's rule against what was measured.
    validation?: Record<
      string,
      Record<
        string,
        { measured: number; simulated: number; ratio: number | null }
      >
    > | null;
    status: string;
    primary: {
      name: string;
      state: string;
      cases_in_the_recording: Record<string, number>;
      needed: number;
      note: string;
    };
    rows: Procedure[];
    detection: Record<
      string,
      {
        live: number;
        in_time: number;
        receipt_to_stored: Quantiles;
        event_to_stored: Quantiles;
      }
    >;
  }>;
  evidence: Part<EvidenceReport>;
  method: Part<MethodReport>;
}

// --- operation, budget, backup ----------------------------------------------------------------

export interface Service {
  key: string;
  name: string;
  module: string;
  state: string;
  state_name: string;
  text: string | null;
  last_success_at: string | null;
  age_seconds: number | null;
  heartbeat_at: string | null;
  backlog: number | null;
  version: string | null;
  reason: string | null;
  resume_at: string | null;
  run_seconds: number | null;
}
export interface Consumer {
  key: string;
  name: string;
  limit: number | null;
  reserved: number | null;
  modelled: number | null;
  measured: number | null;
}
export interface Operations {
  now: string;
  services: {
    items: Service[];
    names: Record<string, string>;
    missing: Record<string, string>;
    versions: {
      known: string[];
      differ: boolean;
      silent: string[];
      signal_rules: string;
    };
    heartbeat_stale_seconds: number;
  };
  budget: Part<{
    day: string;
    resets_at: string;
    limits: Record<string, number | null>;
    today: {
      reserved: number | null;
      modelled: number | null;
      requests: number | null;
      free: number | null;
      billed: number | null;
    };
    month: { reserved_enrichment: number | null; limit: number | null };
    consumers: Consumer[];
    enrichment: {
      available: number | null;
      state: string | null;
      reason: string | null;
      resume_at: string | null;
    };
    billing: {
      running?: string;
      days_left?: number | null;
      policy?: string;
      running_ends_at?: string;
    } | null;
    calibration: string | null;
    computed_at: string | null;
    basis: string;
  }>;
  backup: Backup;
}
export interface BackupRun {
  id: string;
  started_at: string | null;
  finished_at: string | null;
  state: string;
  error: string | null;
}
export type Backup =
  | (Away & { state?: undefined })
  | {
      // Without a finished backup the attempts and warnings are told all the same.
      available: boolean;
      reason: string | null;
      state: string;
      last_success: {
        id: string;
        finished_at: string;
        age_seconds: number;
        size_bytes: number;
        datasets: {
          key: string;
          name: string;
          modules: string[];
          database: string | null;
          schema_versions: Record<string, unknown>;
          size_bytes: number;
          rows: number | null;
          taken_at: string | null;
          held_by: string | null;
        }[];
      } | null;
      last_attempt: BackupRun | null;
      next_run_at: string | null;
      overdue: boolean;
      last_restore_check: {
        at: string;
        backup_id: string;
        state: string;
        seconds: number | null;
        bytes: number | null;
      } | null;
      free_bytes: number | null;
      reserve_bytes: number | null;
      total_bytes: number | null;
      backups: number;
      gaps: { from: string; until: string; hours: number }[];
      forecast: {
        bytes_per_day: number | null;
        days_until_reserve: number | null;
      } | null;
      same_disk: boolean | null;
      warnings: { code: string; text: string }[];
    };
// A target that is missing or cannot be read says nothing about any backup.
export const backupKnown = (
  data: Backup,
): data is Exclude<Backup, { state?: undefined }> =>
  data.available || data.reason === "NO_BACKUP";
export const BACKUP_STATE: Record<string, string> = {
  OK: "Aktuell",
  OVERDUE: "Überfällig",
  FAILED: "Fehlgeschlagen",
  SUSPENDED_LOW_SPACE: "Ausgesetzt: zu wenig Speicher",
  RUNNING: "Läuft gerade",
  NEVER: "Noch keine Sicherung",
};

// --- cross-links --------------------------------------------------------------------------------

export interface SignalLinks {
  total: number;
  by: Partial<Record<StrategyId, Record<string, number>>>;
  qualified: number;
  markets: number;
  items: Item[];
  wallets?: { address: string; signals: number }[];
}
export interface MarketLinks {
  mint: string;
  signals: Part<SignalLinks>;
}
export interface Relation {
  key: string;
  kind: string;
  category: string;
  members: string[];
  member_count: number;
  strength: number | null;
  rule: string;
  mints: string[];
  counter: string | null;
  first_seen_at: string;
  last_seen_at: string;
  current: boolean;
}
export interface WalletLinks {
  address: string;
  signals: Part<SignalLinks>;
  markets: Part<{
    total: number;
    items: {
      mint: string;
      symbol: string | null;
      trades: number;
      buys: number;
      sells: number;
      first_at: string;
      last_at: string;
    }[];
  }>;
  relations: Part<{ items: Relation[] }>;
}
export type Groups = Part<{
  group: Relation | null;
  members: {
    address: string;
    trades: number;
    buys: number;
    sells: number;
    markets: number;
    last_trade_at: string | null;
    signals: number | null;
  }[];
  history: {
    members: number;
    shared: number;
    first_seen_at: string;
    last_seen_at: string;
    markets: number;
  }[];
  signals_missing: string | null;
}>;

export const MARKET_FILTERS = [
  ["all", "Alle"],
  ["persistent", "Dauerhaft aktiv"],
  ["liquid", "Liquidität ab 250.000 USD"],
  ["open", "Prüfung offen"],
] as const;
export type MarketFilter = (typeof MARKET_FILTERS)[number][0];
export interface SignalMarket {
  mint: string;
  symbol: string | null;
  signals: number;
  qualified: number;
  newest_at: string;
  best_score: number | null;
  strategies: Partial<Record<StrategyId, number>>;
  wallets: number;
  groups: number;
  market: MarketRow | null;
}
export type SignalMarkets = Part<{
  total: number;
  signal_markets: number;
  limit: number;
  offset: number;
  filter: MarketFilter;
  market_missing: string | null; // the list stands, the market figures do not
  usd_known?: boolean | null; // false: no market has a value in USD
  items: SignalMarket[];
}>;

// --- reading ---------------------------------------------------------------------------------------

export function hubPath(
  part: string,
  query: Record<string, string | number | null | undefined> = {},
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query))
    if (value !== null && value !== undefined && value !== "")
      search.set(key, String(value));
  const text = search.toString();
  return `intelligence${part ? `/${part}` : ""}${text ? `?${text}` : ""}`;
}

// The lifecycle as the store keeps it: refused and expired never share a step.
export const LIFECYCLE: readonly {
  name: string;
  states: readonly string[];
  filter: Record<string, string>;
}[] = [
  { name: "Beobachtung", states: ["OBSERVED"], filter: { column: "WATCH" } },
  {
    name: "In Prüfung",
    states: ["UNDER_REVIEW", "WAITING_FOR_EVIDENCE"],
    filter: { column: "REVIEW" },
  },
  {
    name: "Paper-Signal",
    states: ["PAPER_SIGNAL"],
    filter: { column: "SIGNAL" },
  },
  { name: "Offen", states: ["PAPER_OPEN"], filter: { state: "PAPER_OPEN" } },
  {
    name: "Beendet",
    states: ["PAPER_CLOSED"],
    filter: { state: "PAPER_CLOSED" },
  },
  {
    name: "Ausstieg ungeklärt",
    states: ["UNRESOLVED"],
    filter: { state: "UNRESOLVED" },
  },
  { name: "Abgelehnt", states: ["REJECTED"], filter: { state: "REJECTED" } },
  { name: "Abgelaufen", states: ["EXPIRED"], filter: { state: "EXPIRED" } },
  {
    name: "Ungültig geworden",
    states: ["INVALIDATED"],
    filter: { state: "INVALIDATED" },
  },
];
export const stepHref = (filter: Record<string, string>): string =>
  signalsHref(filter);

export function bytes(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = Math.max(0, value);
  let i = 0;
  while (n >= 1_000 && i < units.length - 1) {
    n /= 1_000;
    i += 1;
  }
  return `${n.toLocaleString("de-DE", { maximumFractionDigits: n < 10 && i ? 1 : 0 })} ${units[i]}`;
}

const BERLIN = (options: Intl.DateTimeFormatOptions) =>
  new Intl.DateTimeFormat("de-DE", { timeZone: "Europe/Berlin", ...options });
const TIME = BERLIN({ hour: "2-digit", minute: "2-digit" });
const DAY_TIME = BERLIN({
  day: "2-digit",
  month: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});
export const clockTime = (at: string | null | undefined): string =>
  at ? TIME.format(Date.parse(at)) : "–";
export const dayTime = (at: string | null | undefined): string =>
  at ? DAY_TIME.format(Date.parse(at)) : "–";
