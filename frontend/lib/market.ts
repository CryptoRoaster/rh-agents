// Market Intelligence: the shapes of its read-only API, its filters and the German
// words for every code. A missing value is named, never turned into a zero.

export type Tri = boolean | null;

export interface MarketRow {
  mint: string;
  symbol: string | null;
  name: string | null;
  venue: string | null;
  pool: string | null;
  pools: number;
  quote: string | null;
  origin: string;
  in_sample: boolean;
  token_age_seconds: number | null;
  token_age_basis: string | null;
  pool_age_seconds: number | null;
  known_for_seconds: number | null;
  last_observed_at: string | null;
  last_trade_at: string | null;
  evaluated_at: string | null;
  liquidity_usd: number | null;
  liquidity_quote: number | null;
  liquidity_at: string | null;
  liquidity_reason: string | null;
  price_quote: number | null;
  price_usd: number | null;
  price_at: string | null;
  price_change_1h: number | null;
  volume_1h: number | null;
  volume_1h_usd: number | null;
  volume_1h_complete: boolean | null;
  volume_24h: number | null;
  volume_24h_usd: number | null;
  volume_24h_complete: boolean | null;
  active_1h: number | null;
  unknown_1h: number | null;
  active_24h: number | null;
  unknown_24h: number | null;
  active_7d: number | null;
  unknown_7d: number | null;
  seen_end: string | null;
  seen_active: number | null;
  seen_unknown: number | null;
  seen_volume: number | null;
  seen_change: number | null;
  traders_1h: number | null;
  traders_24h: number | null;
  observed_wallets: number | null;
  observed_independent: number | null;
  check: Check;
  security_at: string | null;
  risk_level: string | null;
  score: number | null;
  score_possible: number | null;
  data_quality: string | null;
  evaluability: string | null;
  observation_need: string | null;
  classes: Record<string, Tri>;
  pattern: string | null;
  stage: string;
  stage_reason: string | null;
  spark: (number | null)[] | null;
}

export type Check = "PASSED" | "EXPIRED" | "OPEN" | "WARNING";
export interface Missing {
  available: false;
  reason: string;
}

export interface Capture {
  state: string;
  text: string;
  heartbeat_at?: string | null;
  discovery?: string | null;
  reason?: string | null;
  launch_feed?: string | null;
  last_trade_at?: string | null;
  last_launch_at?: string | null;
  watching?: string[];
  slots?: number;
  last_watch_ended_at?: string | null;
  enrichment?: string | null;
  enrichment_reason?: string | null;
  today?: {
    credits_reserved: number;
    connected_seconds: number;
    outage_seconds: number;
    day_seconds: number;
    trades: number;
  } | null;
  budget?: {
    available?: number | null;
    used_today?: number | null;
    binding?: string | null;
  } | null;
}

export interface SourceState {
  key: string;
  name: string;
  enabled: boolean;
  last_success_at: string | null;
  last_error_at: string | null;
  last_error: string | null;
  requests: number;
}

export type Overview =
  | Missing
  | {
      available: true;
      now: string;
      rules: string;
      summary: Record<string, unknown> | null;
      top: {
        items: MarketRow[];
        tests: { key: string; text: string; markets: number }[];
        complete: boolean;
      };
      capture: Capture;
      service: {
        state: string;
        text: string;
        heartbeat_at: string | null;
        last_error: string | null;
        last_run_at: string | null;
        last_run_state: string | null;
        last_run_failed: number | null;
        age_seconds: number | null;
        stale: boolean;
        remaining: number | null;
        directory: string;
      };
      sources: SourceState[];
      price_reference: {
        at: string | null;
        source: string | null;
        current: boolean;
      };
      wallet_notes: unknown;
    };

export type Screener =
  | Missing
  | {
      available: true;
      now: string;
      total: number;
      offset: number;
      limit: number;
      items: MarketRow[];
    };

export interface MapPoint {
  mint: string;
  symbol: string | null;
  name: string | null;
  x: number;
  y: number;
  unknown: number | null;
  size: number | null;
  age_band: string | null;
  check: Check;
  score: number | null;
  at: string | null;
  liquidity_at: string | null;
}
export type MarketMapData =
  | Missing
  | {
      available: true;
      unit: Unit;
      basis: Basis;
      total: number;
      with_position: number;
      without_position: number;
      shown: number;
      target: { liquidity: number; steps: number } | null;
      points: MapPoint[];
    };

export type Unit = "usd" | "sol";
export type Basis = "now" | "seen";
export type StepState =
  "ACTIVE" | "SILENT" | "PARTIAL" | "UNOBSERVED" | "BEFORE_START";

export interface SeriesPoint {
  at: string;
  state: StepState;
  active_steps: number;
  steps: number;
  trades: number;
  buys: number;
  sells: number;
  volume: number | null;
  volume_complete: boolean;
  volume_usd: number | null;
  volume_usd_complete?: boolean;
  price: number | null;
  price_usd: number | null;
  liquidity: number | null;
}
export type Series =
  | Missing
  | {
      available: true;
      period: Period;
      anchor: Basis;
      step_seconds: number;
      start: string;
      end: string;
      states: Partial<Record<StepState, number>>;
      points: SeriesPoint[];
    };

export interface RiskItem {
  key: string;
  name: string;
  level: "NONE" | "HINT" | "STRONG" | "UNKNOWN";
  value: number | string | string[] | null;
  evidence: string;
  counter: string;
  wallet?: string;
}
export interface ScorePart {
  key: string;
  name: string;
  max: number;
  points: number;
  status: "OK" | "PARTIAL" | "MISSING";
  inputs: Record<string, unknown>;
}
export interface WindowCount {
  trades: number;
  buys: number;
  sells: number;
  buyers: number;
  sellers: number;
  wallets: number;
}
export interface Tally {
  total: number;
  active: number;
  silent: number;
  partial: number;
  unobserved: number;
  before: number;
}
export interface Group {
  hint_key: string;
  kind?: string;
  size?: number;
  strength?: number | null;
  here: string[];
  [key: string]: unknown;
}

export type MarketDetail =
  | Missing
  | {
      available: true;
      now: string;
      market: MarketRow;
      times: Record<string, string | null>;
      creator: {
        address: string;
        basis: string | null;
        markets: number;
      } | null;
      origins: { key: string; text: string; at: string }[];
      detail: {
        risk?: { level: string; items: RiskItem[]; unknown: string[] };
        score?: ScorePart[];
        groups?: Group[];
        pauses?: Record<string, number | null>;
        windows?: Record<string, WindowCount>;
        tallies?: Record<string, Tally>;
        volume_ratio?: number | null;
        turnover_24h?: number | null;
        top3_share?: number | null;
        independent_24h?: number | null;
        liquidity_basis?: string | null;
        liquidity_drop_24h?: number | null;
        foreign_quote_trades?: number | null;
      };
      security: {
        status: string;
        reason?: string | null;
        known_at?: string | null;
        valid?: boolean;
        [key: string]: unknown;
      };
      pools: {
        pool: string;
        venue: string | null;
        quote: string | null;
        created_at: string | null;
        status: string | null;
        liquidity_usd: number | null;
        liquidity_at: string | null;
        source: string | null;
      }[];
      history: {
        as_of: string;
        confirmed_at: string | null;
        score: number | null;
        possible: number | null;
        security: string;
        risk: string | null;
        rules: string;
      }[];
      decisions: {
        at: string;
        kind: string;
        before: string | null;
        after: string | null;
        text: string;
      }[];
      strategies: {
        protocol: string | null;
        variants: {
          variant: string;
          name: string;
          signals: number;
          checked: number;
          priced: number;
        }[];
      };
    };

export interface MarketWallet {
  wallet: string;
  is_creator: boolean;
  trades: number;
  buys: number;
  sells: number;
  volume: number;
  first_at: string;
  last_at: string;
  source: string | null;
  address_kind: string | null;
  analysis_state: string | null;
  watch_state: string | null;
  observed: boolean;
  positions_closed: number | null;
  automated: boolean;
  groups: string[];
  noted: string[];
}
export type MarketWallets =
  | Missing
  | {
      available: true;
      wallets: number;
      trades: number;
      first_trade_at: string | null;
      last_trade_at: string | null;
      shown: number;
      groups: Group[];
      items: MarketWallet[];
    };

export interface Cell {
  markets: number;
  signals: number;
  security_checked: number;
  entries: number;
  exits: number;
  not_executable: number;
  missing_prices: number;
  net: number | null;
  median: number | null;
  hit_rate: number | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  hold_mean: number | null;
  independent_leads: number | null;
  coverage: number | null;
  tokens: number;
  positions: number;
  assessable: boolean;
  verdict: string;
  interval: {
    status: string;
    low?: number | null;
    high?: number | null;
  } | null;
}
export type SegmentView =
  | Missing
  | {
      available: true;
      at: string;
      rules: string;
      floor: { tokens: number; positions: number };
      names: Record<string, string>;
      delays: Record<
        string,
        Record<
          string,
          { total: Cell; sample: Cell; segments: Record<string, Cell> }
        >
      >;
    };

type Range = { low: number; high: number; mean: number } | null;
export interface Variant {
  name: string;
  status: string;
  credits: Range;
  market_hours: Range;
  connected_share: Range;
  idle_share: Range;
  markets: Range;
  new_traders: Range;
  aborted_watches: Range;
  full_courses: Range;
  unused_credits: Range;
  credits_per_market_hour: Range;
  credits_per_new_trader: Range;
  credits_per_full_course: Range;
}
export interface Scenario {
  key: string;
  name: string;
  markets: number | null;
  markets_daily?: number;
  market_hours_per_day: number | null;
  new_wallets_per_day: number | null;
  requests_per_day: number;
  credits_reserved_per_day: number;
  credits_estimated_per_day: number | null;
  credits_proven: number | null;
  credits_per_month: number;
  recoverable_credits_per_day?: number | null;
  queue: string;
  limits: string;
  needs: string[];
}
export type Efficiency =
  | Missing
  | {
      available: true;
      at: string;
      measured: Record<string, unknown> & { status: string };
      variants: Record<string, Variant> | null;
      validation: { note: string } | null;
      limits: string[];
      scenarios?: Scenario[];
    };

export interface Methodology {
  available: true;
  rules: string;
  classes: { key: string; name: string; rule: string }[];
  components: {
    key: string;
    name: string;
    points: number;
    formula: string;
    inputs: string;
    rationale: string;
    uncertainty: string;
  }[];
  correlation: {
    markets: number;
    values: Record<string, Record<string, number | null>>;
  } | null;
  stages: { key: string; name: string }[];
  risks: { key: string; name: string; counter: string }[];
  hypotheses: {
    protocol: string;
    frozen: unknown;
    document: { hypotheses: { id: string; question: string }[]; test: string };
  };
  operation: { policy: string; service: string; directory: string };
  trade_release: string;
}

// --- storage ----------------------------------------------------------------------------

export type StorageBasis = "MEASURED" | "ESTIMATED" | "SIMULATED" | "UNKNOWN";
export type StorageLevel =
  "NORMAL" | "WARNING" | "CRITICAL" | "EMERGENCY" | "UNKNOWN";
export interface StorageSize {
  bytes: number;
  saved: number;
  share: number;
}
export interface StorageSizes {
  status: StorageBasis;
  now: StorageSize | null;
  horizons: Record<string, StorageSize>;
}
export interface StorageScenario {
  key: string;
  name: string;
  grade: "LOSSLESS" | "POTENTIALLY_LOSSY" | "LOSSY" | "NOT_VERIFIED";
  recommended: boolean;
  sizes: StorageSizes;
  risk: string;
  recovery: string;
  periods?: { days: number; grade: string; sizes: StorageSizes }[];
}
export interface StorageGrowth {
  status: StorageBasis;
  meaning: string;
  per_day_now: number | null;
  per_day_settled: number | null;
  added: Record<string, number | null>;
  days_until: Record<"warning" | "critical" | "emergency", number | null>;
  includes_rest: boolean;
}
export type StorageReport =
  | Missing
  | {
      available: true;
      at: string;
      disk: { status: StorageBasis; total: number | null; free: number | null };
      level: { level: StorageLevel; text: string };
      limits: Record<string, { free_gb: number; days: number }>;
      database: {
        database_bytes: number | null;
        schema_bytes: number | null;
      };
      tables: {
        name: string;
        rows: number | null;
        heap: number | null;
        toast: number | null;
        indexes: number | null;
        total: number | null;
      }[];
      forecast: {
        daily: {
          status: StorageBasis;
          complete: boolean; // the other databases are in the total
          window: string | null;
          total: number | null;
          schema: number | null;
        };
        scenarios: Record<"low" | "expected" | "high", StorageGrowth>;
        days_left: {
          status: StorageBasis;
          days: number | null;
          at_most: boolean; // growth of other databases is not in it
          reason: string | null;
        };
        basis: { regular_hours: number; quality: "NONE" | "THIN" | "GOOD" };
      };
      file: {
        status: string;
        points: number;
        skipped_lines: number;
        last_at: string | null;
      };
      simulation: {
        at: string;
        sample: { rows: number; of_rows: number | null; markets: number };
        scenarios: StorageScenario[];
      } | null;
    };

// Decimal units, as disks are sold.
export function bytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  if (value > 0 && value < 1e5) return "< 0,1 MB";
  const large = Math.abs(value) >= 1e9;
  const text = (value / (large ? 1e9 : 1e6)).toLocaleString("de-DE", {
    maximumFractionDigits: 1,
  });
  return `${text} ${large ? "GB" : "MB"}`;
}

// --- filters ----------------------------------------------------------------------------

export const PERIODS = ["1h", "6h", "24h", "7d", "30d"] as const;
export type Period = (typeof PERIODS)[number];
export const PERIOD_TEXT: Record<Period, string> = {
  "1h": "1 h",
  "6h": "6 h",
  "24h": "24 h",
  "7d": "7 T.",
  "30d": "30 T.",
};

export const QUICK = [
  ["all", "Alle"],
  ["older_liquid", "Älter & liquide"],
  ["steady", "Stetiger Handel"],
  ["persistent", "Dauerhaft aktiv"],
  ["established", "Etabliert"],
  ["watch", "Merkliste"],
  ["volume_spike", "Volumenspitzen"],
  ["rediscovered", "Wiederentdeckt"],
] as const;
export type Quick = (typeof QUICK)[number][0] | "sample";

// The first option is the neutral one ("all"); its text names the filter.
export const CHOICES = {
  age: {
    label: "Alter",
    options: [
      ["all", "Alle Altersstufen"],
      ["lt15m", "Unter 15 Min."],
      ["15to60m", "15 bis 60 Min."],
      ["1to6h", "1 bis 6 Std."],
      ["6to24h", "6 bis 24 Std."],
      ["1to7d", "1 bis 7 Tage"],
      ["7to30d", "7 bis 30 Tage"],
      ["30to90d", "30 bis 90 Tage"],
      ["gt90d", "Über 90 Tage"],
      ["ge24h", "Ab 24 Std."],
      ["ge7d", "Ab 7 Tagen"],
      ["unknown", "Alter unbekannt"],
    ],
  },
  liquidity: {
    label: "Liquidität",
    options: [
      ["all", "Alle Liquiditäten"],
      ["lt10k", "Unter 10.000 $"],
      ["10to25k", "10.000 bis 25.000 $"],
      ["25to50k", "25.000 bis 50.000 $"],
      ["50to100k", "50.000 bis 100.000 $"],
      ["100to250k", "100.000 bis 250.000 $"],
      ["250kto1m", "250.000 $ bis 1 Mio. $"],
      ["gt1m", "Über 1 Mio. $"],
      ["ge100k", "Ab 100.000 $"],
      ["ge250k", "Ab 250.000 $"],
      ["sol1", "Ab 1 SOL"],
      ["sol10", "Ab 10 SOL"],
      ["sol50", "Ab 50 SOL"],
      ["sol100", "Ab 100 SOL"],
      ["unknown", "In USD nicht belegt"],
    ],
  },
  activity_1h: {
    label: "Aktivität 1 h",
    options: [
      ["all", "1 h · alle"],
      ["a10", "Mind. 10 von 12"],
      ["a6", "Mind. 6 von 12"],
      ["a1", "Mind. 1 von 12"],
      ["s10", "Zuletzt mind. 10 von 12"],
      ["s6", "Zuletzt mind. 6 von 12"],
      ["unknown", "Derzeit nicht beobachtet"],
    ],
  },
  activity_24h: {
    label: "Aktivität 24 h",
    options: [
      ["all", "24 h · alle"],
      ["a20", "Mind. 20 von 24 Std."],
      ["a12", "Mind. 12 von 24 Std."],
      ["a1", "Mind. 1 von 24 Std."],
    ],
  },
  check: {
    label: "Prüfung",
    options: [
      ["all", "Alle Prüfstände"],
      ["PASSED", "Bestanden"],
      ["EXPIRED", "Abgelaufen"],
      ["OPEN", "Offen"],
      ["WARNING", "Warnung"],
    ],
  },
  venue: {
    label: "Handelsplatz",
    options: [
      ["all", "Alle Märkte"],
      ["PUMP_AMM", "PumpSwap"],
      ["CURVE", "Bonding Curve"],
      ["OTHER", "Andere Börsen"],
    ],
  },
  volume: {
    label: "Volumen 1 h",
    options: [
      ["all", "Alle Volumen"],
      ["v10k", "Ab 10.000 $"],
      ["v50k", "Ab 50.000 $"],
      ["v250k", "Ab 250.000 $"],
      ["sol1", "Ab 1 SOL"],
      ["sol10", "Ab 10 SOL"],
      ["sol50", "Ab 50 SOL"],
      ["sol100", "Ab 100 SOL"],
      ["unknown", "Nicht belegt"],
    ],
  },
  activity_7d: {
    label: "Aktivität 7 Tage",
    options: [
      ["all", "7 Tage · alle"],
      ["a6", "Mind. 6 von 7 Tagen"],
      ["a3", "Mind. 3 von 7 Tagen"],
      ["a1", "Mind. 1 von 7 Tagen"],
    ],
  },
  priority: {
    label: "Priorität",
    options: [
      ["all", "Alle Prioritäten"],
      ["high", "Hoch, ab 60"],
      ["medium", "Mittel, 30 bis 60"],
      ["low", "Niedrig, unter 30"],
    ],
  },
  known_wallets: {
    label: "Beobachtete Wallets",
    options: [
      ["all", "Mit und ohne Wallets"],
      ["w1", "Mind. 1 Wallet"],
      ["w3", "Mind. 3 Wallets"],
    ],
  },
  quality: {
    label: "Datenqualität",
    options: [
      ["all", "Alle Datenstände"],
      ["GOOD", "Gut"],
      ["PARTIAL", "Teilweise"],
      ["THIN", "Dünn"],
      ["NONE", "Keine"],
    ],
  },
  stage: {
    label: "Beobachtungsstufe",
    options: [
      ["all", "Alle Stufen"],
      ["SCREENED", "Vorgeprüft"],
      ["WATCHLIST", "Beobachtungswürdig"],
      ["DEEP_WATCH", "In Beobachtung"],
      ["COOLDOWN", "Pausiert"],
      ["REDISCOVERY", "Wiederentdeckt"],
      ["ARCHIVED", "Archiviert"],
      ["INDEXED", "Nur erfasst"],
    ],
  },
  scope: {
    label: "Umfang",
    options: [
      ["observed", "Mit eigenen Beobachtungen"],
      ["all", "Alle erfassten Token"],
    ],
  },
} as const;
export type ChoiceKey = keyof typeof CHOICES;
export const MAIN_CHOICES: ChoiceKey[] = [
  "age",
  "liquidity",
  "activity_1h",
  "activity_24h",
  "check",
  "venue",
];
export const MORE_CHOICES: ChoiceKey[] = [
  "volume",
  "activity_7d",
  "priority",
  "known_wallets",
  "quality",
  "stage",
  "scope",
];
const CHOICE_KEYS = Object.keys(CHOICES) as ChoiceKey[];

export interface Query extends Record<ChoiceKey, string> {
  q: string;
  quick: Quick;
  wallet: string;
}
export const neutral = (key: ChoiceKey): string => CHOICES[key].options[0][0];

const ADDRESS = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
export const isAddress = (value: string) => ADDRESS.test(value);

export function queryOf(params: URLSearchParams): Query {
  const quick = params.get("quick") ?? "all";
  const wallet = params.get("wallet") ?? "";
  const found = {
    q: cleanQuery(params.get("q") ?? ""),
    quick: ([...QUICK.map((q) => q[0]), "sample"] as string[]).includes(quick)
      ? (quick as Quick)
      : "all",
    wallet: isAddress(wallet) ? wallet : "",
  } as Query;
  for (const key of CHOICE_KEYS) {
    const value = params.get(key) ?? "";
    const known = CHOICES[key].options.some((option) => option[0] === value);
    found[key] = known ? value : neutral(key);
  }
  return found;
}

// Exactly what the proxy lets through: letters, digits, blank and $ . _ -
export function cleanQuery(value: string): string {
  return value
    .replace(/[^\p{L}\p{N} $._-]/gu, "")
    .trim()
    .slice(0, 60);
}

// The own watchlist lives in this browser; the API gets its mints as a filter.
export function marketPath(
  part: "markets" | "map",
  query: Query,
  watchlist: string[],
  extra: Record<string, string>,
): string {
  const search = new URLSearchParams();
  for (const key of CHOICE_KEYS)
    if (query[key] !== neutral(key)) search.set(key, query[key]);
  if (query.q) search.set("q", query.q);
  if (query.wallet) search.set("wallet", query.wallet);
  if (query.quick === "watch") {
    search.set("mints", watchlist.slice(0, MAX_WATCHLIST).join(","));
    search.set("scope", "all");
  } else if (query.quick !== "all") search.set("quick", query.quick);
  // A search or a wallet asks for a token, not for the compared ones only.
  if (query.q || query.wallet) search.set("scope", "all");
  for (const [key, value] of Object.entries(extra)) search.set(key, value);
  return `market-intelligence/${part}?${search}`;
}

export const MAX_WATCHLIST = 200;
export const PAGE = 25;
export const SORTS: Record<string, string> = {
  score: "Priorität",
  symbol: "Token",
  age: "Alter",
  liquidity: "Liquidität in USD",
  liquidity_quote: "Liquidität in SOL",
  volume_1h: "Volumen 1 h",
  volume_24h: "Volumen 24 h",
  change: "Kursentwicklung 1 h",
  active_1h: "Aktivität 1 h",
  active_24h: "Aktivität 24 h",
  seen_active: "Zuletzt beobachtete Aktivität",
  wallets: "Beobachtete Wallets",
  observed: "Letzte Beobachtung",
  security: "Zeitpunkt der Prüfung",
};

// --- words ------------------------------------------------------------------------------

export const CHECK_TEXT: Record<Check, string> = {
  PASSED: "Bestanden",
  EXPIRED: "Abgelaufen",
  OPEN: "Offen",
  WARNING: "Warnung",
};
export const CHECK_TONE: Record<Check, "good" | "warn" | "bad"> = {
  PASSED: "good",
  EXPIRED: "warn",
  OPEN: "warn",
  WARNING: "bad",
};

const VENUES: Record<string, string> = {
  CURVE: "Bonding Curve",
  PUMP_AMM: "PumpSwap",
  RAYDIUM: "Raydium",
  ORCA: "Orca",
  METEORA: "Meteora",
};
export const venueText = (value: string | null | undefined) =>
  value ? (VENUES[value] ?? value.replaceAll("_", " ")) : "Handelsplatz offen";

const WORDS: Record<string, string> = {
  // origins and bases
  LAUNCH_FEED: "Launch-Meldung",
  LOCAL_HISTORY: "früher lokal erfasst",
  WALLET_TRADES: "von bekannten Wallets gehandelt",
  MIGRATION: "Wechsel in einen Pool",
  DIRECTORY: "Marktverzeichnis",
  RANDOM_SAMPLE: "zufällige Vergleichsstichprobe",
  REACTIVATED: "nach Ruhephase wieder aktiv",
  LAUNCH_FEED_RECEIVED: "Eingang der Launch-Meldung",
  FEED_CLAIM: "laut Launch-Meldung",
  TRADE: "aus belegten Trades",
  NOTIFICATION: "aus einer Kontomeldung",
  SCREEN: "aus der Marktprüfung",
  SECURITY_READ: "aus der Sicherheitsablesung",
  READ: "aus einer Ablesung",
  // why a value is missing
  READING_TOO_OLD: "letzte Ablesung zu alt",
  NOT_READ: "nicht gelesen",
  NO_PRICE_REFERENCE: "keine belegte USD-Referenz",
  PRICE_STALE: "USD-Referenz zu alt",
  QUOTE_UNSUPPORTED: "Handelswährung nicht unterstützt",
  UNSUPPORTED_MARKET: "Marktart nicht auswertbar",
  NO_AMOUNT: "kein Betrag belegt",
  NOT_OBSERVED: "nicht beobachtet",
  HOUR_NOT_FULLY_OBSERVED: "Stunde nicht vollständig beobachtet",
  NO_TRADERS_RECORDED: "keine Händler aufgezeichnet",
  VIRTUAL_RESERVES_RESET: "virtuelle Reserven zurückgesetzt",
  TOO_FEW_PRICES: "zu wenige Kurse",
  REFERENCE_NOT_OBSERVED: "zu wenige beobachtete Vergleichsstunden",
  NOT_CHECKED: "noch nicht geprüft",
  EXPIRED: "Prüfung abgelaufen",
  // levels
  GOOD: "gut",
  PARTIAL: "teilweise",
  THIN: "dünn",
  NONE: "keine",
  HIGH: "hoch",
  MEDIUM: "mittel",
  LOW: "niedrig",
  RUNNING: "läuft bereits",
  NO_SIGNALS: "keine Strategiesignale",
  SIGNALS_ONLY: "Signale ohne belegte Kurse",
  PRICED: "Signale mit belegten Kursen",
  // patterns
  SUSTAINED: "anhaltender Handel",
  SPIKE: "kurzer Ausschlag",
  ARTIFICIAL_HINT: "gleichmäßig, aber mit künstlichen Mustern",
  FADING: "Handel lässt nach",
  UNKNOWN: "nicht beurteilbar",
  // stages
  INDEXED: "erfasst",
  SCREENED: "vorgeprüft",
  WATCHLIST: "beobachtungswürdig",
  DEEP_WATCH: "in Beobachtung",
  COOLDOWN: "pausiert",
  REDISCOVERY: "wiederentdeckt",
  ARCHIVED: "archiviert",
  // operation
  WATCHING: "beobachtet",
  CONNECTED: "verbunden",
  DISCONNECTED: "getrennt",
  RECONNECTING: "verbindet neu",
  WAITING_FOR_BUDGET: "wartet auf Budget",
  "BUDGET:WORST_CASE_GUARD": "Reserve für den ungünstigsten Fall",
  SERIES_DAY: "Tagesgrenze der Freigabe",
  IDLE: "ohne Markt",
  PACED: "gleichmäßig über den Tag verteilt",
  NOT_ACTIVATED: "nicht freigegeben",
  ACTIVATED: "freigegeben",
  COMPLETED: "abgeschlossen",
  PASS: "bestanden",
  FAIL: "nicht bestanden",
  // wallets
  SIGNING_KEY: "unterschreibendes Wallet",
  TOKEN_ACCOUNT: "Token-Konto",
  PROGRAM_ADDRESS: "Programmadresse",
  DEEP_ANALYSIS: "vertieft analysiert",
  QUALIFIED: "qualifiziert",
  VALIDATED: "bestätigt",
  DETERIORATING: "zuletzt schlechter",
  PRELIMINARY: "vorläufig bewertet",
  VALIDATION_PENDING: "Bestätigung läuft",
  INSUFFICIENT_DATA: "zu wenige Daten",
  INACTIVE: "inaktiv",
  NEW: "neu",
  QUEUED: "in der Warteschlange",
  COMPLETE: "vollständig",
  DONE: "abgeschlossen",
  SAME_SLOT_BUYS: "kaufen im selben Slot",
  SAME_SLOT_SELLS: "verkaufen im selben Slot",
  CREATOR_SELF_TRADE: "Creator handelt den eigenen Token",
  CREATOR_EARLY_REPEAT: "wiederholt früh bei demselben Creator",
  COMMON_FUNDING: "gemeinsame Finanzierungsquelle",
  // verdicts
  TOO_FEW_CASES: "zu wenige Fälle",
  ENTRY_UNKNOWN: "Einstieg nicht belegt",
  EXIT_UNKNOWN: "Ausstieg nicht belegt",
  NOT_ASSESSABLE: "nicht auswertbar",
  ASSESSABLE: "auswertbar",
};
// A code without a word keeps its own letters, readable, with a mark that it is one.
export function word(code: string | null | undefined): string {
  if (!code) return "unbekannt";
  return WORDS[code] ?? `Kennung ${code.replaceAll("_", " ").toLowerCase()}`;
}

export const STATE_TEXT: Record<StepState, string> = {
  ACTIVE: "Handel belegt",
  SILENT: "belegt ohne Handel",
  PARTIAL: "nur teilweise beobachtet",
  UNOBSERVED: "nicht beobachtet",
  BEFORE_START: "vor dem Start",
};

// --- numbers ----------------------------------------------------------------------------

const plain = (digits: number) =>
  new Intl.NumberFormat("de-DE", {
    minimumFractionDigits: 0,
    maximumFractionDigits: digits,
  });

export function count(value: number | null | undefined): string {
  return value === null || value === undefined ? "–" : plain(0).format(value);
}

export function compact(value: number): string {
  const size = Math.abs(value);
  if (size >= 1e9) return `${plain(2).format(value / 1e9)} Mrd.`;
  if (size >= 1e6) return `${plain(2).format(value / 1e6)} Mio.`;
  if (size >= 1e3) return `${plain(1).format(value / 1e3)} Tsd.`;
  if (size >= 1 || size === 0) return plain(2).format(value);
  if (size < 0.0001) return "< 0,0001";
  return plain(4).format(value);
}

export const dollars = (value: number) => `$${compact(value)}`;
export const sols = (value: number, quote: string | null = "SOL") =>
  `${compact(value)} ${quote ?? "SOL"}`;

// USD where it is proven, else the quote amount, else nothing.
export function amount(
  usd: number | null | undefined,
  own: number | null | undefined,
  quote: string | null = "SOL",
): string | null {
  if (usd !== null && usd !== undefined) return dollars(usd);
  if (own !== null && own !== undefined) return sols(own, quote);
  return null;
}

export function price(value: number, unit: string): string {
  const digits =
    value === 0
      ? 0
      : Math.min(20, Math.max(2, 3 - Math.floor(Math.log10(Math.abs(value)))));
  const text = plain(digits).format(value);
  return unit === "$" ? `$${text}` : `${text} ${unit}`;
}

export function share(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return "–";
  return `${plain(digits).format(value * 100)} %`;
}

export function signedShare(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  const text = new Intl.NumberFormat("de-DE", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
    signDisplay: "exceptZero",
  }).format(value * 100);
  return `${text} %`;
}

export function age(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return "–";
  if (seconds < 3_600) return `${Math.max(0, Math.floor(seconds / 60))} Min.`;
  if (seconds < 86_400) return `${Math.floor(seconds / 3_600)} Std.`;
  return `${Math.floor(seconds / 86_400)} T.`;
}

// "vor 5 Min.", against the API's own clock so a slow page does not lie.
export function ago(at: string | null | undefined, now: string): string {
  if (!at) return "nie";
  const seconds = (Date.parse(now) - Date.parse(at)) / 1_000;
  if (!Number.isFinite(seconds)) return "unbekannt";
  if (seconds < 60) return `vor ${Math.max(0, Math.round(seconds))} s`;
  return `vor ${age(seconds)}`;
}

const MOMENT = new Intl.DateTimeFormat("de-DE", {
  day: "2-digit",
  month: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});
export function moment(at: string | null | undefined): string {
  if (!at) return "unbekannt";
  const date = new Date(at);
  return Number.isNaN(date.getTime()) ? "unbekannt" : MOMENT.format(date);
}

export const tone = (value: number | null | undefined) =>
  !value ? undefined : value > 0 ? "up" : "down";

export function shortMint(mint: string): string {
  return `${mint.slice(0, 4)}…${mint.slice(-4)}`;
}
export const title = (row: { symbol: string | null; mint: string }) =>
  row.symbol ?? shortMint(row.mint);

// --- the age groups of the map ------------------------------------------------------------

export type AgeGroup = "young" | "day" | "older" | "unknown";
export function ageGroup(band: string | null): AgeGroup {
  if (band === null || band === "unknown") return "unknown";
  if (["lt15m", "15to60m"].includes(band)) return "young";
  return ["1to6h", "6to24h"].includes(band) ? "day" : "older";
}

// A quiet interval keeps the last price: nothing traded, so nothing changed. An
// unobserved one ends the line: what happened there is not known.
export function chartRows(
  points: SeriesPoint[],
  measure: "price" | "liquidity" | "volume",
  usd: boolean,
): {
  at: number;
  value: number | null;
  state: StepState;
  trades: number;
  partial: boolean; // the value is a lower bound
}[] {
  let last: number | null = null;
  return points.map((p) => {
    const own =
      measure === "price"
        ? usd
          ? p.price_usd
          : p.price
        : measure === "liquidity"
          ? p.liquidity
          : usd
            ? p.volume_usd
            : p.volume;
    let value = own;
    if (measure !== "volume") {
      if (own !== null) last = own;
      else if (p.state === "SILENT") value = last;
      else if (p.state !== "ACTIVE") last = null;
    } else if (own === null && p.state === "SILENT") value = 0;
    const whole = usd ? p.volume_usd_complete : p.volume_complete;
    return {
      at: Date.parse(p.at),
      value,
      state: p.state,
      trades: p.trades,
      partial:
        measure === "volume" &&
        value !== null &&
        p.state !== "SILENT" &&
        whole === false,
    };
  });
}

// Twenty-four hours out of 288 steps, by the same rule the backend uses.
export function hoursOf(points: SeriesPoint[]): StepState[] {
  const found: StepState[] = [];
  for (let i = 0; i + 12 <= points.length; i += 12) {
    const states = points
      .slice(i, i + 12)
      .map((p) => p.state)
      .filter((s) => s !== "BEFORE_START");
    if (states.length === 0) found.push("BEFORE_START");
    else if (states.includes("ACTIVE")) found.push("ACTIVE");
    else if (states.every((s) => s === "SILENT")) found.push("SILENT");
    else if (states.every((s) => s === "UNOBSERVED")) found.push("UNOBSERVED");
    else found.push("PARTIAL");
  }
  return found;
}
