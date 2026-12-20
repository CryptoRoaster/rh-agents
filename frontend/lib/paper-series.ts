// The continuous paper series (RH-CONTINUOUS-PAPER-TRADING-01): the
// controller's state, its windows and the books summed over its evidenced
// windows, as `GET /api/solana/paper-series` gives them. Nothing is computed
// or assumed here; a missing figure stays "nicht belegt".
import type { Tone } from "./console-data";
import type { Rule } from "./paper-trading";

export const SERIES_PATH = "paper-series";

export type SeriesState =
  | "RUNNING"
  | "WAITING_FOR_BUDGET"
  | "WAITING_FOR_NEXT_WINDOW"
  | "STOPPED"
  | "ERROR";

export interface SeriesBook {
  rule: Rule;
  windows_counted: number;
  entries: number;
  closed_trades: number;
  wins: number;
  losses: number;
  unresolved_positions: number;
  pnl_after_all_costs_lamports: number;
  costs_lamports: number;
  hit_rate: number | null;
  max_drawdown_lamports: number | null;
  best_trade_lamports: number | null;
  worst_trade_lamports: number | null;
}

export interface SeriesWindow {
  pilot: string;
  window_id: string | null;
  slot?: string | null;
  phase: string;
  outcome: string | null;
  code: string | null;
  number?: number;
  started_at?: string | null;
  ended_at?: string | null;
}

export interface SeriesBudget {
  available: number;
  needed: number;
  enough: boolean;
  binding: string;
  reset_at: string | null;
}

export interface SeriesView {
  view: string;
  available: boolean;
  reason: string;
  series_id?: string;
  state?: SeriesState;
  reported_state?: string | null;
  updated_at?: string | null;
  next_window_at?: string | null;
  series?: {
    starts_at: string | null;
    ends_at: string | null;
    max_windows: number | null;
    max_windows_per_day: number | null;
    slots_utc: string[] | null;
  } | null;
  budget?: SeriesBudget | null;
  current?: { pilot: string; provisional: boolean } | null;
  windows?: SeriesWindow[];
  skipped_slots?: { slot: string | null; reason: string | null }[];
  cumulative?: {
    books: SeriesBook[];
    totals: {
      windows_evidenced: number;
      candidates_pool: number;
      follows: number;
      decision_instants: number;
      reserved_credits: number;
    };
    excluded: { pilot: string; rule?: string; reason: string }[];
  };
  trade_release: string;
}

export const STATE_TEXT: Record<SeriesState, string> = {
  RUNNING: "Beobachtungsfenster läuft",
  WAITING_FOR_BUDGET: "Wartet auf Budget",
  WAITING_FOR_NEXT_WINDOW: "Wartet auf nächstes Fenster",
  STOPPED: "Gestoppt",
  ERROR: "Fehler – gestoppt, kein automatischer Neustart",
};

export const STATE_TONE: Record<SeriesState, Tone> = {
  RUNNING: "green",
  WAITING_FOR_BUDGET: "orange",
  WAITING_FOR_NEXT_WINDOW: "blue",
  STOPPED: "slate",
  ERROR: "red",
};

const REASON_TEXT: Record<string, string> = {
  NO_SERIES: "Kein Dauerbetrieb eingerichtet",
  NEXT_SLOT: "nächster Zeitslot",
  WINDOW_RUNNING: "Fenster läuft",
  WINDOW_STARTING: "Fenster startet",
  KILL_SWITCH: "Kill-Switch (STOP-Datei)",
  SERIES_REVOKED: "Serienfreigabe widerrufen",
  SERIES_EXPIRED: "Serienfreigabe abgelaufen",
  SERIES_EXPIRED_WAITING_FOR_BUDGET:
    "Serienfreigabe während Budgetwartezeit abgelaufen",
  SERIES_COMPLETE: "alle Fenster der Serie gelaufen",
  CONTROLLER_NOT_REPORTING: "Steuerung meldet sich nicht",
  STATUS_UNREADABLE: "Status nicht lesbar",
  HOST_CLOCK_OFFSET: "Uhrabweichung des Hosts",
  CONSUMER_DAY: "Tagesanteil MONITORING ausgeschöpft",
  DAY: "Tagesbudget ausgeschöpft",
  MONTH: "Monatsbudget ausgeschöpft",
  BILLING: "Abrechnungsperiode ausgeschöpft oder nicht registriert",
};

export function seriesState(view: SeriesView): SeriesState | null {
  return view.available && view.state ? view.state : null;
}

export function reasonText(code: string | null | undefined): string {
  if (!code) return "–";
  return REASON_TEXT[code] ?? code;
}

const CAP_NAME: Record<string, string> = {
  CONSUMER_DAY: "Tagesanteil MONITORING",
  DAY: "Tagesbudget",
  MONTH: "Monatsbudget",
  BILLING: "Abrechnungsperiode",
};

// The ledger cap that leaves the least, named without saying it is exhausted.
export function capName(code: string | null | undefined): string {
  if (!code) return "–";
  return CAP_NAME[code] ?? code;
}

export function hitRate(value: number | null): string {
  if (value === null || !Number.isFinite(value)) return "nicht belegt";
  return `${(value * 100).toLocaleString("de-DE", { maximumFractionDigits: 1 })} %`;
}
