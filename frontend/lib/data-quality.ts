// The exit comparison, the data quality, the costs and the system status:
// response types and words. Every figure comes from the read-only API.
import type { CurvePoint, Figures, Interval, Missing } from "./strategy";

// --- exit comparison ------------------------------------------------------------------------

export const EXIT_VARIANTS = [
  ["A2", "Nachahmung"],
  ["B3_60", "Konsens"],
  ["C", "Muster"],
  ["M", "Momentum"],
  ["RANDOM", "Zufall"],
] as const;

export const EXIT_FAMILIES: Record<string, string> = {
  ALL: "Alle Exits",
  TIME: "Zeit",
  PROFIT: "Gewinnziel",
  LOSS: "Verlustgrenze",
  TRAIL: "Nachgezogene Grenze",
  STAGED: "Gestaffelt",
  WALLET: "Wallet-Verhalten",
  MARKET: "Marktverhalten",
  RISK: "Sicherheitsrisiko",
};
export const EXIT_MARKETS: Record<string, string> = {
  any: "Alle Märkte",
  curve: "Nur Bonding Curve",
  migrated: "Zu PumpSwap gewechselt",
};
export const EXIT_SOURCES: Record<string, string> = {
  any: "Alle belegten Kurse",
  trades: "Nur lückenlose Trades",
  states: "Nur Kontostände",
};

export const EXIT_WARNINGS: Record<string, [string, string]> = {
  DIFFERENT_CASE_COUNTS: [
    "Unterschiedliche Fallzahlen.",
    "Die Exits sind nur eingeschränkt vergleichbar. „Identische Fälle“ vergleicht alle an denselben Positionen.",
  ],
  WAITING_RULES_FAVOURED: [
    "Wartende Exits wirken zu gut.",
    "Ihre fehlenden Ausstiege sind keine Verluste von null, sie sind unbekannt.",
  ],
  SECURITY_NOT_PROVEN: [
    "Theoretische Obergrenze.",
    "Märkte ohne Sicherheitsnachweis zählen mit. Ein solcher Einstieg wäre nicht zulässig.",
  ],
  FEW_CASES: [
    "Sehr wenige Fälle.",
    "Eine Reihenfolge der Exits lässt sich daraus nicht ableiten.",
  ],
  TRADERS_NOT_PROVEN: [
    "Exits nach Wallet-Verhalten haben weniger Fälle.",
    "Wer verkauft, ist nur belegt, wo jeder Trade beobachtet wurde.",
  ],
};

export interface ExitRow {
  code: string;
  name: string;
  rule: string;
  family: string;
  reference: boolean;
  longer: boolean;
  needs_traders: boolean;
  primary: boolean;
  figures: Figures;
  signals: number;
  entries: number;
  exit_missing: number;
  exit_missing_share: number | null;
  worst_case_net: number | null;
  triggers: Record<string, number>;
  left_on_table_median: number | null;
  against_reference: {
    pairs: number;
    losses_avoided: number;
    gains_missed: number;
    better: number;
    worse: number;
    difference: Interval | null;
  } | null;
  forward: { positions: number; net: number | null };
}

export type ExitComparison =
  | Missing
  | {
      available: true;
      protocol: string;
      cutoff_at: string;
      exits: ExitRow[];
      warnings: string[];
      curves: Record<string, CurvePoint[]>;
      excursion: {
        cases: number;
        mfe_median?: number | null;
        mae_median?: number | null;
        mfe_at_median?: number | null;
      };
      reach: {
        signals: number;
        stages: Record<string, number>;
        gaps: Record<string, number>;
        gap_names: Record<string, string>;
        delay: number;
      };
      validation: {
        hypotheses: {
          variant: string;
          name: string;
          exit: string;
          exit_name: string;
          why: string;
        }[];
        horizons: {
          hours: number;
          due_at: string;
          state: string;
          evaluated_at: string | null;
          verdicts: Record<string, string>;
        }[];
      };
      options: { max_picked: number };
    };

export type ExitCases =
  | Missing
  | {
      available: true;
      picked: string[];
      total: number;
      offset: number;
      limit: number;
      cases: {
        key: string;
        mint: string;
        signal_at: string;
        wallet: string | null;
        exits: Record<
          string,
          {
            reason: string;
            detail: string | null;
            net: number | null;
            held: number | null;
          }
        >;
        mfe: number | null;
        mae: number | null;
        seconds: number;
      }[];
    };

// What the bars of the comparison show. `fees` leaves out slippage and impact:
// those are losses of price, not fees.
export type ExitMetric = "net" | "mean" | "fees" | "drawdown" | "coverage";
export const EXIT_METRICS = [
  ["net", "Netto"],
  ["mean", "Ø je Position"],
  ["fees", "Gebührenanteil"],
  ["drawdown", "Drawdown"],
  ["coverage", "Abdeckung"],
] as const;

export function exitValue(row: ExitRow, metric: ExitMetric): number | null {
  const f = row.figures;
  if (metric === "coverage")
    return row.exit_missing_share === null ? null : 1 - row.exit_missing_share;
  if (!f.positions) return null;
  if (metric === "net") return f.net ?? null;
  if (metric === "mean") return f.mean ?? null;
  if (metric === "drawdown") return f.max_drawdown ?? null;
  return f.turnover
    ? ((f.trading ?? 0) + (f.network ?? 0) + (f.priority ?? 0)) / f.turnover
    : null;
}

// --- data quality -------------------------------------------------------------------------------

export interface QualityFigures {
  from: string;
  to: string;
  hours: number;
  durations: {
    watches: number;
    markets: number;
    subscription_median: number | null;
    subscription_max: number | null;
    account_watches: number;
    account_median: number | null;
    trade_span_median: number | null;
    markets_with_trades: number;
    continuous_median: number | null;
    markets_reaching: Record<string, number>;
    end_reasons: Record<
      string,
      { watches: number; name: string; median_seconds: number | null }
    >;
  };
  security: {
    markets: number;
    markets_live: number;
    readings: number;
    verdicts: Record<string, number>;
  };
  capture: {
    trades: number;
    wallets: number;
    outage_seconds: number;
    connected_seconds: number;
    reconnects: number;
  };
  funnel: Record<
    string,
    {
      steps: {
        key: string;
        name: string;
        count: number;
        lost: Record<string, number>;
      }[];
    }
  >;
}

export type DataQuality =
  | Missing
  | {
      available: true;
      period: string;
      current: QualityFigures;
      comparison: { before: QualityFigures; after: QualityFigures } | null;
      activation: Record<
        "security" | "observation",
        { enabled: boolean; day_credits: number }
      >;
      pools: Record<string, number>;
      gap_names: Record<string, string>;
      horizons: number[];
      live_since: string | null;
      exits_frozen: boolean;
    };

// --- costs ------------------------------------------------------------------------------------------

export type Costs =
  | Missing
  | {
      available: true;
      days: string[];
      areas: {
        key: string;
        basis: "MEASURED" | "PLANNED";
        requests: number;
        reserved: number;
        expected: number;
        cap: number;
        connections: string;
        bytes: number | null;
        rows_per_day: number | null;
        cpu_seconds?: number;
        insight: string;
      }[];
      scenarios: {
        key: string;
        name: string;
        day_cap: number;
        usual_day: number;
        month_at_cap: number;
        within_day: boolean;
        within_month: boolean;
        enrichment_items: number | null;
        observed_after_signal: boolean;
        security_live: boolean;
        needs: string[];
      }[];
      limits: Record<"day" | "month" | "enrichment" | "discovery", number>;
      reserved: number;
      per_result: Record<string, number | null>;
      today: { requests: number; reserved: number; expected: number };
      avoided: {
        days: number;
        known: number;
        cached: number;
        listings: number;
        requests: number;
      };
      distinct_markets: number | null;
      calibration: {
        readings: {
          period: string;
          need: string;
          readings: number;
          intervals: {
            from: string;
            to: string;
            delta: number | null;
            calls: number;
            verdict: string;
          }[];
          now: {
            verdict: string;
            last_reading: number | null;
            last_reading_at: string | null;
            dashboard_if_billed_1: [number, number];
            dashboard_if_worst_case: [number, number];
          } | null;
        } | null;
        decision: string | null;
      };
      computed_at: string | null;
    };

export const AREA_NAMES: Record<string, string> = {
  DISCOVERY: "Discovery",
  ENRICHMENT: "Wallet-Anreicherung",
  SECURITY: "Sicherheitsprüfung",
  OBSERVATION: "Vertiefte Beobachtung",
  LOCAL: "Lokale Auswertung",
};
export const RESULT_NAMES: Record<string, string> = {
  new_wallet: "neue Wallet",
  new_trade: "neuer Trade",
  evaluable_wallet: "auswertbare Wallet",
  observed_position: "Signal mit belegtem Einstieg",
  evaluable_signal: "Signal mit belegtem Ausstieg",
  complete_signal: "Signal mit vollständigem Verlauf",
};
export const READING_VERDICTS: Record<string, string> = {
  MEASURED_SINGLE_METHOD: "1 Credit gemessen",
  SUPPORTS_BILLED_1: "stützt 1 Credit je Aufruf",
  SUPPORTS_WORST_CASE: "stützt den höheren Preis",
  NO_CALLS: "keine Aufrufe",
  USAGE_OUTSIDE_LEDGER: "Nutzung außerhalb des Ledgers",
  INCONCLUSIVE: "nicht eindeutig",
  NOT_SEPARABLE: "nicht trennbar",
  AWAITING_DASHBOARD_READING: "Ablesung fehlt",
};

// --- system status ------------------------------------------------------------------------------------

export type PartState =
  | "HEALTHY"
  | "DEGRADED"
  | "RECOVERING"
  | "WAITING_FOR_BUDGET"
  | "WAITING_FOR_DATA"
  | "STALE"
  | "ERROR"
  | "STOPPED"
  | "DISABLED";

export interface Incident {
  began_at: string;
  recovered_at?: string | null;
  ended_at?: string | null;
  parts: Record<string, { name?: string; text?: string; state?: string }>;
}

export type SystemState =
  | Missing
  | {
      available: true;
      at: string;
      stale: boolean;
      overall: PartState;
      parts: {
        key: string;
        name: string;
        state: PartState;
        text: string;
        last_success: string | null;
        code: string | null;
      }[];
      incident: Incident | null;
      history: Incident[];
      facts: {
        last_trade?: string | null;
        last_wallet?: string | null;
        last_write?: string | null;
        trades_day?: number | null;
        wallets_day?: number | null;
        database_bytes?: number | null;
        disk_free?: number | null;
        process?: { memory: number; cpu_time: string } | null;
        credits_today?: number | null;
        credits_limit?: number | null;
        period_ends?: string | null;
      };
      transport: string;
      transport_reason: string | null;
      maintenance_until: string | null;
    };

export function bytes(value: number | null | undefined): string {
  if (value === null || value === undefined) return "unbekannt";
  const [divisor, unit] =
    value >= 1e9 ? [1e9, "GB"] : value >= 1e6 ? [1e6, "MB"] : [1e3, "kB"];
  return `${(value / Number(divisor)).toLocaleString("de-DE", { maximumFractionDigits: 1 })} ${unit}`;
}
