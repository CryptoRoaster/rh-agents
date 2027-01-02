// The strategy research page: response types, its URL state and its formats.
// Every figure comes from the research API; nothing is computed or filled in here.

export const STRATEGY_IDS = ["A", "B", "C", "M"] as const;
export type StrategyId = "A" | "B" | "C" | "M" | "R" | "F";

// A to C as in lib/signals.ts: one strategy, one colour on every page.
export const SERIES: Record<
  StrategyId,
  { letter: string; name: string; short: string; color: string }
> = {
  A: {
    letter: "A",
    name: "Wallet-Nachahmung",
    short: "Nachahmung",
    color: "#255fe8",
  },
  B: {
    letter: "B",
    name: "Wallet-Konsens",
    short: "Konsens",
    color: "#0a9a7b",
  },
  C: {
    letter: "C",
    name: "Marktmuster",
    short: "Marktmuster",
    color: "#8e4fe0",
  },
  M: { letter: "M", name: "Momentum", short: "Momentum", color: "#8895a9" },
  R: {
    letter: "Z",
    name: "Zufälliger Einstieg",
    short: "Zufall",
    color: "#a9b3c2",
  },
  F: {
    letter: "S",
    name: "Erster sicherer Zeitpunkt",
    short: "Erster sicherer",
    color: "#a9b3c2",
  },
};

// --- URL state ---------------------------------------------------------------------------

export const FILTERS = {
  period: ["24h", "7d", "14d", "30d", "90d", "all"],
  delay: ["5", "15", "30", "60", "120"],
  size: ["0.01", "0.05", "0.1", "0.25", "0.5"],
  cost: ["none", "standard", "stress"],
  sample: ["all", "common"],
  security: ["proven", "theoretical"],
  exit: [
    "T60",
    "T30",
    "T120",
    "T300",
    "RISK",
    "STAGED",
    "TRAIL",
    "FADE",
    "CREATOR",
    "WALLET",
  ],
  phase: ["all", "dev", "forward"],
  quality: ["all", "linked"],
  profile: [
    "any",
    "EARLY_LAUNCH",
    "POST_CHECK_ENTRY",
    "MOMENTUM",
    "BREAKOUT",
    "PULLBACK",
    "SCALPING",
    "STAGED_ENTRY",
    "LONGER_HOLD",
    "CREATOR_RELATED",
    "AUTOMATED_PATTERN",
  ],
  age: ["any", "lt5m", "5to60m", "gt60m", "unknown"],
  liquidity: ["any", "lt5", "5to20", "gt20"],
  market_phase: ["any", "EARLY_CURVE", "MID_CURVE", "LATE_CURVE"],
} as const;
export type FilterKey = keyof typeof FILTERS;
export type Filters = Record<FilterKey, string>;

export const DEFAULTS: Filters = {
  period: "30d",
  delay: "30",
  size: "0.1",
  cost: "standard",
  sample: "all",
  security: "proven",
  exit: "T60",
  phase: "all",
  quality: "all",
  profile: "any",
  age: "any",
  liquidity: "any",
  market_phase: "any",
};
export const ADVANCED: FilterKey[] = [
  "exit",
  "phase",
  "quality",
  "profile",
  "age",
  "liquidity",
  "market_phase",
];

export const FILTER_TEXT: Record<FilterKey, Record<string, string>> = {
  period: {
    "24h": "24 Stunden",
    "7d": "7 Tage",
    "14d": "14 Tage",
    "30d": "30 Tage",
    "90d": "90 Tage",
    all: "Gesamt",
  },
  delay: {
    "5": "5 Sek.",
    "15": "15 Sek.",
    "30": "30 Sek.",
    "60": "60 Sek.",
    "120": "120 Sek.",
  },
  size: {
    "0.01": "0,01 SOL",
    "0.05": "0,05 SOL",
    "0.1": "0,10 SOL",
    "0.25": "0,25 SOL",
    "0.5": "0,50 SOL",
  },
  cost: {
    none: "Ohne Kosten (nur Referenz)",
    standard: "Realistisch (Standard)",
    stress: "Belastungstest",
  },
  sample: { all: "Alle Fälle", common: "Gemeinsame" },
  security: {
    proven: "Nur belegte Sicherheit",
    theoretical: "Theoretische Obergrenze",
  },
  exit: {
    T60: "60 s nach Einstieg",
    T30: "30 s nach Einstieg",
    T120: "120 s nach Einstieg",
    T300: "300 s nach Einstieg",
    RISK: "Verlust- und Gewinngrenze",
    STAGED: "Gestaffelte Gewinnmitnahme",
    TRAIL: "Nachgezogene Grenze",
    FADE: "Nachlassende Aktivität",
    CREATOR: "Sicherheitsereignis",
    WALLET: "Exit des Wallets (nur A)",
  },
  phase: {
    all: "Alle Daten",
    dev: "Entwicklungsdaten",
    forward: "Vorwärtsprüfung",
  },
  quality: { all: "Alle belegten Kurse", linked: "Nur lückenlose Ketten" },
  profile: {
    any: "Alle",
    EARLY_LAUNCH: "Früher Launch",
    POST_CHECK_ENTRY: "Nach Marktprüfung",
    MOMENTUM: "Momentum",
    BREAKOUT: "Ausbruch",
    PULLBACK: "Rücksetzer",
    SCALPING: "Scalping",
    STAGED_ENTRY: "Gestaffelter Einstieg",
    LONGER_HOLD: "Längere Haltedauer",
    CREATOR_RELATED: "Creator-Bezug",
    AUTOMATED_PATTERN: "Automatisiert",
  },
  age: {
    any: "Alle",
    lt5m: "Unter 5 Min.",
    "5to60m": "5 bis 60 Min.",
    gt60m: "Über 60 Min.",
    unknown: "Unbekannt",
  },
  liquidity: {
    any: "Alle",
    lt5: "Unter 5 SOL",
    "5to20": "5 bis 20 SOL",
    gt20: "Über 20 SOL",
  },
  market_phase: {
    any: "Alle",
    EARLY_CURVE: "Frühe Kurve",
    MID_CURVE: "Mittlere Kurve",
    LATE_CURVE: "Späte Kurve",
  },
};
export const FILTER_NAME: Record<FilterKey, string> = {
  period: "Zeitraum",
  delay: "Zeitversatz",
  size: "Einsatz",
  cost: "Kosten",
  sample: "Stichprobe",
  security: "Sicherheit",
  exit: "Ausstieg",
  phase: "Datenphase",
  quality: "Datenqualität",
  profile: "Handelsprofil",
  age: "Tokenalter",
  liquidity: "Liquidität",
  market_phase: "Marktphase",
};

export function filtersOf(search: URLSearchParams): Filters {
  const found = { ...DEFAULTS };
  for (const key of Object.keys(FILTERS) as FilterKey[]) {
    const value = search.get(key);
    if (value !== null && (FILTERS[key] as readonly string[]).includes(value))
      found[key] = value;
  }
  return found;
}

export function filterQuery(
  filters: Filters,
  extra: Record<string, string> = {},
) {
  const query = new URLSearchParams();
  for (const key of Object.keys(FILTERS) as FilterKey[])
    query.set(key, filters[key]);
  for (const [key, value] of Object.entries(extra))
    if (value !== "") query.set(key, value);
  return query.toString();
}

export function researchPath(
  part: string,
  filters: Filters,
  extra: Record<string, string> = {},
) {
  return `strategy-research${part ? `/${part}` : ""}?${filterQuery(filters, extra)}`;
}

// What the side panel shows: `detail:A`, `signals:A2`, `signal:<key>`, `wallet:<address>` …
export type PanelView =
  | { kind: "detail"; id: StrategyId }
  | { kind: "signals"; variant: string }
  | { kind: "signal"; key: string }
  | { kind: "wallet"; address: string }
  | {
      kind:
        | "sensitivity"
        | "consensus"
        | "patterns"
        | "wallets"
        | "validation"
        | "methodology"
        | "exits"
        | "quality"
        | "costs"
        | "system";
    };

export function panelOf(value: string | null): PanelView | null {
  if (!value) return null;
  const [kind, arg = ""] = value.split(":", 2);
  if (kind === "detail" && /^[ABCMRF]$/.test(arg))
    return { kind, id: arg as StrategyId };
  if (kind === "signals" && /^[A-Z0-9_]{1,24}$/.test(arg))
    return { kind, variant: arg };
  if (kind === "signal" && /^[0-9a-f]{64}$/.test(arg))
    return { kind, key: arg };
  if (kind === "wallet" && /^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(arg))
    return { kind, address: arg };
  if (
    kind === "sensitivity" ||
    kind === "consensus" ||
    kind === "patterns" ||
    kind === "wallets" ||
    kind === "validation" ||
    kind === "methodology" ||
    kind === "exits" ||
    kind === "quality" ||
    kind === "costs" ||
    kind === "system"
  )
    return { kind };
  return null;
}

// --- formats -----------------------------------------------------------------------------

function fixed(value: number, digits: number) {
  return value.toLocaleString("de-DE", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

// Lamports as SOL. Null is "–" (not known), never 0.
export function sol(value: number | null | undefined, digits = 3): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "–";
  return fixed(value / 1e9, digits);
}

export function signed(value: number | null | undefined, digits = 3): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "–";
  const text = fixed(Math.abs(value) / 1e9, digits);
  if (Number(text.replace(/\./g, "").replace(",", ".")) === 0) return text;
  return `${value > 0 ? "+" : "−"}${text}`;
}

export function share(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "–";
  return `${fixed(value * 100, digits)} %`;
}
/** One that is at least so much: what is shown is never more. */
export function shareAtLeast(value: number | null | undefined): string {
  if (value === null || value === undefined) return share(value);
  return share(Math.floor(value * 1_000 + 1e-6) / 1_000);
}

export function signedShare(
  value: number | null | undefined,
  digits = 1,
): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "–";
  return `${value > 0 ? "+" : value < 0 ? "−" : ""}${fixed(Math.abs(value) * 100, digits)} %`;
}

export function ratio(value: number | null | undefined): string {
  return value === null || value === undefined || !Number.isFinite(value)
    ? "–"
    : fixed(value, 2);
}

export function tone(value: number | null | undefined) {
  return !value ? undefined : value > 0 ? "up" : "down";
}

// --- response types ----------------------------------------------------------------------

export type Interval =
  | {
      status: "COMPUTED";
      low: number;
      high: number;
      p_not_positive: number;
      observed?: number;
    }
  | { status: "NOT_COMPUTABLE" | "BASELINE"; reason?: string };

export interface Figures {
  positions: number;
  status: string;
  tokens?: number;
  days?: number;
  net?: number;
  gross?: number;
  trading?: number;
  impact?: number;
  slippage?: number;
  network?: number;
  priority?: number;
  mean?: number;
  median?: number;
  hit_rate?: number;
  roi?: number;
  profit_factor?: number | null;
  max_drawdown?: number;
  losing_streak?: number;
  hold_mean?: number;
  turnover?: number;
  peak_capital?: number;
  without_top1?: number | null;
  without_top3?: number | null;
  best_token_share?: number | null;
  interval?: Interval;
  robustness?: string;
}

export interface Summary {
  variant: string;
  exit: string;
  signals: number;
  signal_tokens: number;
  security_checked: number;
  security_passed: number;
  permitted: number;
  entries_proven: number;
  coverage: number | null;
  funnel: Record<string, number>;
  still_open: number;
  exit_missing_share: number | null;
  worst_case_net: number | null;
  figures: Figures;
}

export interface Short {
  positions: number;
  tokens: number;
  net: number | null;
  mean: number | null;
  hit_rate: number | null;
}

export interface CurvePoint {
  at: string;
  net: number;
  drawdown: number;
  return: number;
  n: number;
}

export interface StrategyView extends Summary {
  id: StrategyId;
  name: string;
  short: string;
  variant_name: string;
  rule: string;
  curve: CurvePoint[];
  against_momentum?: Interval;
  sample_warning: string | null;
  research_status?: "EXPLORATORY" | "VALIDATED";
  validation_verdict?: string;
  samples?: Record<
    "dev" | "forward",
    Short & { signals: number; days: number }
  >;
}

export interface Missing {
  available: false;
  reason: string;
}

export interface Protocol {
  protocol: string;
  frozen_at: string;
  cutoff_at: string;
  operator?: string;
}

export interface ResearchRun {
  started_at: string;
  finished_at: string | null;
  state: string;
  markets: number;
  failed: number;
  remaining: number;
  seconds: number | null;
}

export type Overview =
  | Missing
  | {
      available: true;
      generated_at: string;
      protocol: Protocol;
      operation: {
        activation: { enabled: boolean; since: string } | null;
        last_check: ResearchRun | null;
        last_work: ResearchRun | null;
        stale: boolean;
        markets: number;
        markets_pending: number;
        markets_failed: number;
        signals: number;
        newest_trade_at: string | null;
      };
      window: {
        requested_from: string | null;
        observed_from: string | null;
        days_requested: number;
        days_observed: number;
        complete: boolean;
        days: { day: string; trades: number; markets: number }[];
      };
      strategies: StrategyView[];
      common_cases: number;
      common_by_pair: Record<string, number>;
      reasons: Record<string, string>;
    };

export type StrategyDetail =
  | Missing
  | (StrategyView & {
      available: true;
      reasons: Record<string, string>;
      variants: (Summary & {
        code: string;
        name: string;
        rule: string;
        primary: boolean;
        positive_after_multiple_testing: boolean;
      })[];
      tested_variants: number;
      exits: (Summary & {
        code: string;
        name: string;
        rule: string;
        primary: boolean;
      })[];
      delays: (Summary & { delay: number })[];
      path: {
        positions: number;
        complete?: number;
        mfe_median?: number;
        mae_median?: number;
        mfe_at_median?: number;
        mae_at_median?: number;
        by_hold?: { seconds: number; n: number; median: number }[];
      };
      groups: Record<string, ({ group: string } & Short)[]>;
      tokens: ({ address: string } & Short)[];
      wallets: ({ address: string } & Short)[];
    });

export interface SensitivityCell extends Short {
  delay: number;
  size: number;
  signals: number;
  coverage: number | null;
  exit_unknown: number;
  same: Short;
}
export type Sensitivity =
  | Missing
  | {
      available: true;
      delays: number[];
      sizes: number[];
      strategies: {
        id: StrategyId;
        name: string;
        variant: string;
        cells: SensitivityCell[];
      }[];
    };

export interface CostParts {
  gross: number;
  trading: number;
  impact: number;
  slippage: number;
  network: number;
  priority: number;
  net: number;
}

export interface SignalRow {
  key: string;
  variant: string;
  reason: string;
  reason_detail: string | null;
  status: "counted" | "excluded" | "open" | "unknown";
  mint: string;
  signal_at: string;
  known_at: string;
  detection_seconds: number;
  phase: string;
  entry_at: string | null;
  exit_at: string | null;
  net: number | null;
  costs: CostParts | null;
  lead_wallet: string | null;
  wallets: {
    address: string;
    at: string;
    lamports?: number;
    cohort?: string;
    voice?: string;
    prior_net?: number;
    prior_closed?: number;
  }[];
  cohort: string | null;
  pattern: string | null;
  security: string;
  security_detail: Record<string, unknown> | null;
  market_kind: string;
  market_phase: string;
  liquidity: number | null;
  token_age: number | null;
  known_then: boolean | null;
  features: Record<string, unknown>;
  consensus: {
    voices: number;
    wallets: number;
    net: number;
    top_share: number | null;
    dependence: string[];
    independence: string;
    span_seconds: number;
    buy_sell_ratio: number | null;
  } | null;
  after: {
    complete: boolean;
    members_sold_120?: number;
    further_buyers_120?: number;
  } | null;
}

export type Signals =
  | Missing
  | {
      available: true;
      variant: string;
      strategy: StrategyId;
      total: number;
      counts: Record<string, number>;
      offset: number;
      limit: number;
      reasons: Record<string, string>;
      rows: SignalRow[];
    };

export type SignalDetail = SignalRow & {
  available: true;
  exit_rule: string;
  entry_price: string | null;
  entry_basis: string | null;
  exit_prices: (string | null)[];
  exit_trigger: string | null;
  worst_case_net: number | null;
  path: {
    mfe: number;
    mae: number;
    mfe_at: number;
    mae_at: number;
    complete: boolean;
  } | null;
  reasons: Record<string, string>;
  others: {
    variant: string;
    strategy: StrategyId;
    name: string;
    signal: boolean;
    key?: string;
    reason?: string;
    status?: string;
    net?: number | null;
    seconds_apart?: number;
  }[];
};

export type Patterns =
  | Missing
  | {
      available: true;
      reasons: Record<string, string>;
      patterns: (Partial<Summary> & {
        code: string;
        name: string;
        rule: string;
        status: string;
        against_random?: Interval;
        against_momentum?: Interval;
        forward?: Short & { signals: number };
      })[];
    };

export type VerdictItem = Summary & {
  verdict: string;
  missing: string[];
  against_momentum?: Interval;
};

export type Validation =
  | Missing
  | {
      available: true;
      protocol: Protocol;
      horizons: {
        hours: number;
        due_at: string;
        state: "PENDING" | "DUE" | "EVALUATED";
        elapsed_share: number;
        minimums: Record<string, number>;
        evaluated_at: string | null;
        results: {
          bases: Record<string, Record<string, VerdictItem>>;
        } | null;
      }[];
      interim: { bases: Record<string, Record<string, VerdictItem>> };
      hypotheses: {
        id: string;
        strategy: string;
        question: string;
        variant: string;
        rule: string;
        status: string;
      }[];
      protocols: { protocol: string; frozen_at: string; current: boolean }[];
      follower_audit: FollowerAudit | null;
    };

export interface FollowerAudit {
  computed_at: string;
  population: string;
  size: number;
  delays: {
    delay: number;
    wallets: number;
    wallets_priced: number;
    positions: number;
    entries_proven: number;
    priced: number;
    missing: Record<string, number>;
    figures: Figures;
    same_positions: { n: number; figures: Figures };
  }[];
  compared: {
    from: number;
    to: number;
    both: number;
    change_on_same: number;
    no_longer_priced: number;
    their_net_at_5: number;
    newly_priced: number;
    their_net: number;
    difference: number;
  }[];
}

export type WalletRows =
  | Missing
  | {
      available: true;
      total: number;
      offset: number;
      limit: number;
      rows: ({
        address: string;
        signals: number;
        coverage: number;
        excluded: Record<string, number>;
        roi: number | null;
        gross: number | null;
        wallet_roi_same: number | null;
        evidence: string;
      } & Short)[];
    };

export type WalletView =
  | Missing
  | {
      available: true;
      address: string;
      signals: number;
      bases: Record<
        "proven" | "theoretical",
        (Summary & { delay: number; same: Short })[]
      >;
      entries: {
        market_phase: Record<string, number>;
        market_kind: Record<string, number>;
        token_age: Record<string, number>;
        liquidity: Record<string, number>;
        return_60_median: number | null;
      };
      exits: {
        hold_median: number | null;
        staged_sales: number;
        added_buys: number;
        reentries: number;
        still_open: number;
      };
      consensus: {
        key: string;
        mint: string;
        at: string;
        wallets: number;
        voices: number | null;
      }[];
      examples: {
        key: string;
        mint: string;
        at: string;
        security: string;
        market_phase: string;
        wallet: {
          net: number | null;
          status: string;
          hold_seconds: number | null;
        } | null;
      }[];
    };

export type Methodology =
  | (Missing & { rules?: unknown })
  | {
      available: true;
      protocol: Protocol;
      rules: {
        costs: {
          base_fee: number;
          priority_fee: number;
          slippage_bps: Record<string, number>;
          failed_attempts: Record<string, number>;
        };
        entry: {
          min_real_sol: number;
          max_top10: string;
          security_max_age: number;
          max_open: number;
        };
        exits: Record<string, { name: string; rule: string }>;
        case_seconds: number;
      };
      sources: {
        source: string;
        name: string;
        states: string;
        missing: string;
        use: string;
        trades: number;
        markets: number;
        first_at: string | null;
        last_at: string | null;
      }[];
      observation_need: {
        markets_with_security: number;
        standard_markets_7d: number;
        productive_per_day: number;
        calls_per_day: number;
        expected_credits_per_day: number;
        why: string;
      };
      agents: {
        contract: string;
        activation: string;
        agents: {
          agent: string;
          role: string;
          verdict: string;
          finding: string;
        }[];
      };
      previous_agent_decisions: { comparable: boolean; reason: string };
    };

// --- texts for codes ---------------------------------------------------------------------

export const CODE_TEXT: Record<string, string> = {
  UNKNOWN: "unbekannt",
  PASS: "belegt",
  FAIL: "nicht bestanden",
  STANDARD: "Standard-Kurve",
  MAYHEM: "Mayhem-Kurve",
  EARLY_CURVE: "Frühe Kurve",
  MID_CURVE: "Mittlere Kurve",
  LATE_CURVE: "Späte Kurve",
  LT_5M: "Unter 5 Min.",
  "5_TO_60M": "5 bis 60 Min.",
  GT_60M: "Über 60 Min.",
  LT_5: "Unter 5 SOL",
  "5_TO_20": "5 bis 20 SOL",
  GT_20: "Über 20 SOL",
  LT_30S: "Wallet hielt unter 30 s",
  "30_TO_120S": "Wallet hielt 30 bis 120 s",
  GT_120S: "Wallet hielt über 120 s",
  STILL_OPEN: "Wallet-Position offen",
  WEAK: "schwach",
  MODERATE: "mittel",
  STRONG: "stark",
  NOT_ASSESSABLE: "nicht beurteilbar",
  EXPLORATORY: "explorativ",
  INSUFFICIENT: "zu wenig Fälle",
  INSUFFICIENT_EVIDENCE: "zu wenig Daten",
  SUPPORTED: "bestätigt",
  NOT_SUPPORTED: "nicht bestätigt",
  CONTRADICTED: "widerlegt",
  PENDING: "ausstehend",
  DUE: "fällig",
  EVALUATED: "ausgewertet",
  ACTIVE: "aktiv",
  SEPARATE: "getrennt berichtet",
  REJECTED: "verworfen",
  SUCCESS: "positive Vorgeschichte",
  CONTROL: "Kontrollgruppe",
  NO_HISTORY: "ohne Vorgeschichte",
  CONSENSUS: "Konsens",
  NO_EVIDENCE: "kein Sicherheitsnachweis",
  ONLY_LATER_EVIDENCE: "Nachweis erst nach dem Signal",
  EVIDENCE_TOO_OLD: "Nachweis zu alt",
  CREATOR_NOT_COUNTED: "Creator nicht mitgezählt",
  SAME_SLOT: "Käufe im selben Slot",
  RELATION_HINT: "Beziehungshinweis zwischen Käufern",
  TIME: "Zeit abgelaufen",
  STOP: "Verlustgrenze",
  PROFIT: "Gewinnmitnahme",
  TRAIL: "Nachgezogene Grenze",
  FADE: "Aktivität ließ nach",
  CREATOR_SALE: "Verkauf des Creators",
  WALLET: "Verkauf der Wallet",
  TOO_FEW_TOKENS: "weniger als 5 unabhängige Token",
  TOO_FEW_TOKENS_ON_ONE_SIDE: "auf einer Seite weniger als 5 Token",
  NO_OVERLAP: "Stichproben überlappen zu wenig",
  LINKED_TRADES: "lückenlose Trade-Kette",
  OBSERVED_SILENCE: "beobachtete Ruhe",
  ENTRY_NO_PROVEN_SUCCESSOR: "Kurs beim Einstieg nicht belegt",
  EXIT_NO_PROVEN_SUCCESSOR: "Kurs beim Ausstieg nicht belegt",
  EXIT_CURVE_LIMIT: "Kurve konnte Verkauf nicht bedienen",
  EXIT_LIMIT: "Ausstieg nach strengerer Regel nicht belegt",
  AMM_LEG_NOT_PRICED: "Ausstieg auf PumpSwap, kein Kurs",
  ALREADY_COVERED: "bereits abgedeckt",
  USEFUL_WITH_DATA: "nützlich, Daten fehlen",
  TOO_EARLY: "zu früh",
  UNCHANGED: "unverändert",
  SECURITY_UNKNOWN: "Sicherheit nicht belegt",
  SECURITY_FAILED: "Sicherheit nicht bestanden",
  SECURITY_REJECTED: "Sicherheit nicht bestanden",
  SECURITY_INCOMPLETE: "Sicherheitsprüfung unvollständig",
  SECURITY_STALE: "Sicherheitsnachweis zu alt",
  VALIDATION_PENDING: "Prüfung steht aus",
  EXIT_TRADERS_NOT_PROVEN: "Verkäufe der Wallets nicht belegt",
  W_SALE: "Verkauf der Wallet",
  W_PART: "Anteiliger Verkauf der Wallet",
  W_FULL: "Wallet ganz ausgestiegen",
  W_TWO: "Zwei Konsens-Wallets verkauften",
  W_FADE: "Keine neuen Käufer",
  M_FADE: "Kein Kaufvolumen",
  M_SELL: "Verkaufsdruck",
  M_LIQ: "Liquidität fiel",
  M_MOM: "Momentum verloren",
  S_CREATOR: "Creator verkaufte",
  S_SECURITY: "Sicherheit verletzt",
};

export function code(value: string | null | undefined): string {
  if (!value) return "unbekannt";
  return CODE_TEXT[value] ?? value.toLowerCase().replaceAll("_", " ");
}
